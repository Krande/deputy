"""Pure logic for the ``release-watch`` command — semver compare + file rewrite.

No network, no git, no filesystem: version strings and file text in, decisions
and patched text out, so every rule here unit-tests without a repo. The
orchestration (query upstream, read/write the file, commit, push, open the PR)
lives in :func:`deputy.flows.release_watch`.

Version pin discovery uses a **regex with one capture group**. The capture group
(group 1) marks the exact substring holding the pinned version; the rewrite
replaces only that span, leaving the rest of the line — package name, quotes,
comparators, comments — untouched. This keeps the mechanism explicit and easy to
reason about across arbitrary file formats (requirements files, TOML, YAML,
workflow files) without teaching deputy each one's schema.

Container images get a second, structural style: an ``image`` target selects
containers by name in YAML manifests and writes the **full** image reference
(``<image>:<tag>``). Nothing is matched against the old value, so a container
pointed at another registry in the meantime is put back on the release image
instead of being missed by a pattern written for the release registry.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable

# Defaults a target may override in deputy.toml.
DEFAULT_BRANCH_PREFIX = "deputy/release-watch"
DEFAULT_PR_TITLE = "chore: bump {name} to {version}"
DEFAULT_LABELS: list[str] = ["dependencies"]

# Idempotency marker embedded in the PR body: one open PR per target, matched by
# head branch, with this marker as a secondary, human-visible signal.
MARKER_TEMPLATE = "<!-- deputy-release-watch:{name} -->"

_SEMVER_RE = re.compile(
    r"^(?P<major>\d+)"
    r"(?:\.(?P<minor>\d+))?"
    r"(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"  # build metadata is ignored for precedence
)


def normalize_version(raw: str) -> str:
    """Strip a single leading ``v``/``V`` and surrounding whitespace."""
    s = raw.strip()
    return s[1:] if s[:1] in ("v", "V") else s


def parse_version(raw: str | None) -> tuple[int, int, int, str | None] | None:
    """Parse ``raw`` into ``(major, minor, patch, prerelease)`` or ``None``.

    Accepts a leading ``v``, missing minor/patch (default to 0), a ``-prerelease``
    suffix, and ``+build`` metadata (ignored). Returns ``None`` for anything that
    isn't a recognisable semver-ish tag, so callers can skip junk tags.
    """
    if raw is None:
        return None
    m = _SEMVER_RE.match(normalize_version(raw))
    if not m:
        return None
    return (
        int(m.group("major")),
        int(m.group("minor") or 0),
        int(m.group("patch") or 0),
        m.group("pre"),
    )


def _cmp_prerelease(a: str | None, b: str | None) -> int:
    """Compare two prerelease strings per semver §11: a released version (no
    prerelease) outranks a prerelease; otherwise compare dot-separated
    identifiers (numeric numerically, else lexically; numeric < alphanumeric;
    a longer set of identifiers wins when all prior ones are equal)."""
    if a is None and b is None:
        return 0
    if a is None:  # a is a full release, b is a prerelease
        return 1
    if b is None:
        return -1
    aids, bids = a.split("."), b.split(".")
    for ai, bi in zip(aids, bids, strict=False):
        an, bn = ai.isdigit(), bi.isdigit()
        if an and bn:
            if int(ai) != int(bi):
                return -1 if int(ai) < int(bi) else 1
        elif an != bn:
            return -1 if an else 1  # numeric identifiers rank lower
        elif ai != bi:
            return -1 if ai < bi else 1
    if len(aids) != len(bids):
        return -1 if len(aids) < len(bids) else 1
    return 0


def _cmp_parsed(pa: tuple[int, int, int, str | None], pb: tuple[int, int, int, str | None]) -> int:
    for x, y in zip(pa[:3], pb[:3], strict=False):
        if x != y:
            return -1 if x < y else 1
    return _cmp_prerelease(pa[3], pb[3])


def compare_versions(a: str, b: str) -> int:
    """Return -1/0/1 for ``a`` <, ==, > ``b`` by semver precedence.

    Raises ``ValueError`` if either side isn't parseable — callers comparing a
    pinned value are expected to hand in real versions.
    """
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        bad = a if pa is None else b
        raise ValueError(f"not a version: {bad!r}")
    return _cmp_parsed(pa, pb)


def is_newer(candidate: str, current: str) -> bool:
    """True when ``candidate`` is a strictly newer version than ``current``."""
    return compare_versions(candidate, current) > 0


def is_prerelease(version: str | None) -> bool:
    """True for a version with a ``-prerelease`` part; False for anything unparseable."""
    parsed = parse_version(version)
    return parsed is not None and parsed[3] is not None


def pick_latest_tag(tags: Iterable[str], pinned: str | None = None) -> str | None:
    """Return the highest semver-valid tag from ``tags`` (junk tags skipped).

    Pre-releases count only when ``pinned``, the version now in use, is one itself:
    a stable pin never moves to a release candidate that happens to be the highest tag.
    """
    prereleases = is_prerelease(pinned)
    best_parsed: tuple[int, int, int, str | None] | None = None
    best_raw: str | None = None
    for tag in tags:
        parsed = parse_version(tag)
        if parsed is None or (parsed[3] is not None and not prereleases):
            continue
        if best_parsed is None or _cmp_parsed(parsed, best_parsed) > 0:
            best_parsed, best_raw = parsed, tag
    return best_raw


def none_found(what: str, pinned: str | None) -> str:
    """The reason to report when :func:`pick_latest_tag` found nothing for ``pinned``."""
    if is_prerelease(pinned):
        return what
    return f"{what} (pre-releases are skipped: the current pin is not one)"


def target_files(target: dict) -> list[str]:
    """Return the files a watch target covers, from ``files`` or ``file``.

    A target may pin the same dependency in more than one file. ``files`` takes
    a list and bumps them together in one branch, one commit, one PR, so pins
    that must move in lockstep cannot drift apart across separately-merged PRs.
    ``file`` remains the single-file spelling, and separate targets remain
    separate PRs — the way to watch the same upstream in two places that are
    *meant* to move independently. Giving both keys is a config mistake worth
    failing on rather than silently honouring one.
    """
    listed, single = target.get("files"), target.get("file")
    if listed is not None and single is not None:
        raise KeyError(f"release_watch target {target.get('name')!r}: set files or file, not both")
    if listed is not None:
        if isinstance(listed, str) or not listed:
            raise KeyError(
                f"release_watch target {target.get('name')!r}: files must be a non-empty list"
            )
        return list(listed)
    if single is None:
        raise KeyError(f"release_watch target {target.get('name')!r}: needs files or file")
    return [single]


def oldest_version(versions: list[str]) -> str:
    """Return the lowest version by semver precedence.

    Used to pick the ``current`` pin for a multi-file target: if the files have
    drifted apart (one bumped by hand, one missed), comparing upstream against
    the *oldest* is what keeps the bump firing until every file has caught up.
    Raises ``ValueError`` via :func:`compare_versions` on an unparseable pin,
    the same way the single-file comparison already does.
    """
    return min(versions, key=functools.cmp_to_key(compare_versions))


def _match_capture(m: re.Match[str], pattern: str) -> str:
    """Capture group 1 when the pattern defines one, else the whole match.

    Raises ``ValueError`` when a pattern defines capture group 1 and that group
    did not participate in the match (for example ``lib(?:==(\\S+))?`` matching
    ``lib``), rather than returning ``None`` or splicing into span ``(-1, -1)``.
    """
    if not m.groups():
        return m.group(0)
    val = m.group(1)
    if val is None:
        raise ValueError(f"pattern {pattern!r} matched {m.group(0)!r} without capturing group 1")
    return val


def find_pinned(text: str, pattern: str) -> str | None:
    """Return the currently-pinned version in ``text`` per ``pattern``.

    ``pattern`` is a regex; capture group 1 (if present) is the version, else the
    whole match is used. Returns ``None`` when the pattern doesn't match.
    """
    m = re.search(pattern, text)
    if m is None:
        return None
    return _match_capture(m, pattern)


def replace_pinned(
    text: str, pattern: str, new_version: str, *, only_older: bool = False
) -> tuple[str, int]:
    """Rewrite the pinned version in ``text`` to ``new_version``.

    Replaces only capture group 1's span for each match (or the whole match when
    the pattern has no group), preserving everything around it. Returns
    ``(new_text, count)`` where ``count`` is the number of replacements.

    With ``only_older``, a match already on ``new_version`` or a newer one keeps its
    text and is not counted, so a bump never lowers a pin.
    """
    rx = re.compile(pattern)
    count = 0

    def _sub(m: re.Match[str]) -> str:
        nonlocal count
        whole = m.group(0)
        captured = _match_capture(m, pattern)
        if only_older and not is_newer(new_version, captured):
            return whole
        count += 1
        if not m.groups():
            return new_version
        # Splice new_version into group 1's span, relative to the whole match.
        base = m.start(0)
        start, end = m.start(1) - base, m.end(1) - base
        return whole[:start] + new_version + whole[end:]

    return rx.sub(_sub, text), count


def render_pr_body(
    name: str, current: str, new_version: str, upstream_repo: str, marker: str
) -> str:
    """Render the dependency-bump PR body (Markdown), carrying ``marker``."""
    return (
        f"{marker}\n\n"
        f"Bumps **{name}** from `{current}` to `{new_version}`.\n\n"
        f"Upstream: `{upstream_repo}` — release `{new_version}`.\n\n"
        f"_Opened automatically by `deputy release-watch`._\n"
    )


# ── image targets ────────────────────────────────────────────────────────────
# A target with ``image`` selects containers by name in YAML manifests and writes
# the full image reference, instead of splicing a version into a regex match.

DEFAULT_TAG_TEMPLATE = "{version}"
DEFAULT_ON_OTHER_IMAGE = "replace"
ON_OTHER_IMAGE_CHOICES = ("replace", "skip")


def split_image_ref(ref: str) -> tuple[str, str | None]:
    """Split an image reference into ``(repository, tag)``.

    ``registry.example.com:5000/team/app:1.2.3`` ->
    ``("registry.example.com:5000/team/app", "1.2.3")``. A registry port is not a
    tag -- the tag's colon comes after the last ``/``. A ``@digest`` suffix is
    dropped, and a reference without a tag gives ``None``.
    """
    name = ref.strip().split("@", 1)[0]
    colon, slash = name.rfind(":"), name.rfind("/")
    if colon > slash:
        return name[:colon], name[colon + 1 :]
    return name, None


def release_pin(
    image_ref: str, release_image: str, tag_template: str = DEFAULT_TAG_TEMPLATE
) -> str | None:
    """The version ``image_ref`` pins, when it is ``release_image`` on a version tag.

    ``None`` means the container is not on a release of that image: another
    repository or registry (a development build, say), or a tag that is not a
    version, such as ``latest`` or ``sha-abc1234``.

    What ``tag_template`` writes before and after the version (``app-{version}-slim``)
    is taken off first: ``app-2.0.0-slim`` is version 2.0.0, not another tag or a
    pre-release of it. A tag without that prefix or suffix is read as it stands, so
    its absence alone never makes a bump.
    """
    repo, tag = split_image_ref(image_ref)
    if repo != release_image or tag is None:
        return None
    prefix, sep, suffix = tag_template.partition("{version}")
    if sep:
        tag = tag.removeprefix(prefix).removesuffix(suffix)
    if parse_version(tag) is None:
        return None
    return normalize_version(tag)


def image_target_containers(target: dict) -> list[str]:
    """Validate an ``image`` target and return the container names it selects."""
    name = target.get("name")
    if target.get("pattern") is not None:
        raise KeyError(f"release_watch target {name!r}: set image or pattern, not both")
    containers = target.get("containers")
    if isinstance(containers, str) or not containers:
        raise KeyError(
            f"release_watch target {name!r}: an image target needs a non-empty containers list"
        )
    on_other = target.get("on_other_image", DEFAULT_ON_OTHER_IMAGE)
    if on_other not in ON_OTHER_IMAGE_CHOICES:
        raise KeyError(
            f"release_watch target {name!r}: on_other_image must be one of "
            f"{', '.join(ON_OTHER_IMAGE_CHOICES)}, got {on_other!r}"
        )
    return list(containers)


def render_image_pr_body(
    name: str,
    current: list[str],
    new_ref: str,
    upstream_repo: str,
    marker: str,
    *,
    release_url: str = "",
    extra: str = "",
) -> str:
    """Render the image-bump PR body (Markdown), listing what each container ran.

    ``release_url`` links the release and ``extra`` (``pr_body``) is added below it.
    """
    release = f"[latest release]({release_url})" if release_url else "latest release"
    extra = f"{extra.strip()}\n\n" if extra.strip() else ""
    was = "\n".join(f"- {line}" for line in current)
    return (
        f"{marker}\n\n"
        f"Sets **{name}** to `{new_ref}`.\n\n"
        f"Currently:\n{was}\n\n"
        f"Upstream: `{upstream_repo}` — {release}.\n\n"
        f"{extra}"
        f"_Opened automatically by `deputy release-watch`._\n"
    )


# ── groups, follows, gates, pins ─────────────────────────────────────────────
# The pieces below serve the plan/apply engine in :mod:`deputy.release_watch_plan`
# (groups, ``follows``, ``available`` gates, ``run`` commands, ``--json``).

DEFAULT_GROUP_PR_TITLE = "chore: bump {summary}"
GROUP_MARKER_TEMPLATE = "<!-- deputy-release-watch-group:{name} -->"
ON_WAITING_CHOICES = ("hold", "wait")
DEFAULT_ON_WAITING = "hold"
SOURCE_CHOICES = ("github", "conda")


def target_locations(target: dict) -> list[tuple[str, str]]:
    """The ``(file, pattern)`` pairs a pattern target rewrites.

    ``locations = [{file, pattern}, ...]`` gives each file its own pattern -- one
    version written in several shapes (``"1.2.3"`` in one file, ``"==1.2.3"`` in
    another). The older ``file``/``files`` + ``pattern`` spelling is one pattern
    for every file and stays valid; mixing the two is a config error.
    """
    name = target.get("name")
    locs = target.get("locations")
    if locs is None:
        return [(f, target["pattern"]) for f in target_files(target)]
    if any(target.get(k) is not None for k in ("file", "files", "pattern")):
        raise KeyError(
            f"release_watch target {name!r}: set locations, or file/files + pattern, not both"
        )
    if isinstance(locs, dict) or not locs:
        raise KeyError(f"release_watch target {name!r}: locations must be a non-empty list")
    out = []
    for loc in locs:
        if not isinstance(loc, dict) or not loc.get("file") or not loc.get("pattern"):
            raise KeyError(
                f"release_watch target {name!r}: each location needs a file and a pattern"
            )
        out.append((loc["file"], loc["pattern"]))
    return out


def find_all_pinned(text: str, pattern: str) -> list[str]:
    """Every version ``pattern`` captures in ``text`` (group 1, else the whole match)."""
    return [_match_capture(m, pattern) for m in re.finditer(pattern, text)]


def env_name(prefix: str, name: str) -> str:
    """``DEPUTY_VERSION`` + ``my-lib`` -> ``DEPUTY_VERSION_MY_LIB``."""
    return f"{prefix}_{re.sub(r'[^A-Za-z0-9]', '_', name).upper()}"


def parse_pin_args(values: list[str]) -> dict[str, str]:
    """``["a=1.2.3", "b=v2.0.0"]`` -> ``{"a": "1.2.3", "b": "2.0.0"}``.

    ``name=latest`` is accepted and means "not forced", so a caller that always
    passes every name can still ask for the newest of some of them.
    """
    out: dict[str, str] = {}
    for raw in values:
        name, sep, version = raw.partition("=")
        name, version = name.strip(), version.strip().lstrip("=").strip()
        if not sep or not name or not version:
            raise ValueError(f"--pin {raw!r}: expected name=version")
        if name in out:
            raise ValueError(f"--pin {name!r} given twice")
        if version != "latest" and parse_version(version) is None:
            raise ValueError(f"--pin {raw!r}: {version!r} is not a version")
        out[name] = "latest" if version == "latest" else normalize_version(version)
    return out


# ── version specs (the ``follows.range`` check) ──────────────────────────────
# A range read out of an upstream file is written the way that ecosystem writes
# it: conda/pixi (">=1.2,<1.3", "1.2.*", "1.2"), pip ("~=1.2", "==1.2.*").
# `,` is AND, `|` is OR.

_CLAUSE_RE = re.compile(r"^(>=|<=|==|!=|~=|>|<|=)?\s*v?([0-9][0-9A-Za-z.+-]*?)(\.\*)?$")


def _prefix_match(version: str, prefix: str) -> bool:
    want = prefix.split(".")
    got = normalize_version(version).split("-")[0].split(".")
    got += ["0"] * (len(want) - len(got))
    return [p.lstrip("0") or "0" for p in got[: len(want)]] == [p.lstrip("0") or "0" for p in want]


def _clause_ok(version: str, clause: str) -> bool:
    clause = clause.strip()
    if clause in ("", "*"):
        return True
    m = _CLAUSE_RE.match(clause)
    if not m:
        raise ValueError(f"cannot read version spec clause {clause!r}")
    op, ref, star = m.group(1) or "", m.group(2), m.group(3)
    if star:
        hit = _prefix_match(version, ref)
        return not hit if op == "!=" else hit
    if op == "=" or (not op and ref.count(".") < 2):
        return _prefix_match(version, ref)
    if op == "~=":
        parts = ref.split(".")
        return compare_versions(version, ref) >= 0 and _prefix_match(
            version, ".".join(parts[:-1]) or parts[0]
        )
    c = compare_versions(version, ref)
    return {
        ">=": c >= 0,
        "<=": c <= 0,
        ">": c > 0,
        "<": c < 0,
        "==": c == 0,
        "!=": c != 0,
        "": c == 0,
    }[op]


def spec_satisfied(version: str, spec: str) -> bool:
    """Does ``version`` satisfy ``spec`` (``,`` = AND, ``|`` = OR)?

    Raises ``ValueError`` on a clause it cannot read -- a range it does not
    understand must not silently pass.
    """
    return any(all(_clause_ok(version, c) for c in alt.split(",")) for alt in spec.split("|"))
