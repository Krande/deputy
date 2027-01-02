"""Tests that deputy preserves LF, CRLF and mixed line endings when rewriting files."""

from __future__ import annotations

import datetime as dt
import pathlib
import subprocess

import pytest

from deputy.flows import gitops_update, release_watch
from deputy.packages import add_changelog_entry, changelog_entry
from deputy.release_watch_plan import (
    MODE_NO_COMMIT,
    MODE_PUSH,
    ReleaseWatchEngine,
    publish_report,
    run_units,
    unit_for_group,
    unit_for_target,
)
from deputy.textfile import read_text, restore_line_endings, write_text
from fakes import FakeGitHubClient
from release_repo import git, make_release_repo

IMAGE_YAML_LINES = [
    "apiVersion: apps/v1",
    "kind: Deployment",
    "metadata:",
    "  name: web",
    "spec:",
    "  template:",
    "    spec:",
    "      containers:",
    "        - name: app",
    "          image: ghcr.io/example/app:1.0.0",
    "        - name: sidecar",
    "          image: busybox:1.36",
]

GITOPS_YAML_LINES = [
    "kind: Pod",
    "metadata:",
    "  name: web  # kept",
    "spec:",
    "  containers:",
    "    - name: main",
    "      image: registry.example.com/web:1.0.0",
]


def _make_repo(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, raw_files: dict[str, bytes]
) -> pathlib.Path:
    """Real repo with raw byte contents committed as-is (no text-mode newline mangling)."""
    work = make_release_repo(tmp_path, monkeypatch, files={"README.txt": "init\n"}, tags=())
    for rel, content in raw_files.items():
        full = work / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "chore: add fixtures")
    git(work, "push", "-q", "origin", "main")
    return work


def _git_bytes(cwd: pathlib.Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def _diff_changed_line_counts(
    origin: pathlib.Path, base: str, branch: str, path: str
) -> tuple[int, int]:
    """Return ``(removed_lines, added_lines)`` for ``path`` between ``base`` and ``branch``."""
    raw = _git_bytes(origin, "diff", "--unified=0", base, branch, "--", path)
    removed = 0
    added = 0
    for line in raw.splitlines():
        if line.startswith(b"---") or line.startswith(b"+++"):
            continue
        if line.startswith(b"-"):
            removed += 1
        elif line.startswith(b"+"):
            added += 1
    return removed, added


def _origin(work: pathlib.Path) -> pathlib.Path:
    return work.parent / "origin.git"


# ── plain release_watch (pattern targets) ────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "before", "after", "pattern"),
    [
        (
            "crlf-basic",
            b"# pins\r\nlib == 1.0.0\r\nother == 2.0.0\r\n",
            b"# pins\r\nlib == 1.2.0\r\nother == 2.0.0\r\n",
            r"lib == ([\d.]+)",
        ),
        (
            "lf-basic",
            b"# pins\nlib == 1.0.0\nother == 2.0.0\n",
            b"# pins\nlib == 1.2.0\nother == 2.0.0\n",
            r"lib == ([\d.]+)",
        ),
        (
            "mixed",
            b"# pins\r\nlib == 1.0.0\nother == 2.0.0\r\nlast == 3.0.0\n",
            b"# pins\r\nlib == 1.2.0\nother == 2.0.0\r\nlast == 3.0.0\n",
            r"lib == ([\d.]+)",
        ),
        (
            "mixed-edited-crlf-line",
            b"# pins\nlib == 1.0.0\r\nother == 2.0.0\n",
            b"# pins\nlib == 1.2.0\r\nother == 2.0.0\n",
            r"lib == ([\d.]+)",
        ),
        (
            "crlf-no-trailing-eol",
            b"# pins\r\nlib == 1.0.0",
            b"# pins\r\nlib == 1.2.0",
            r"lib == ([\d.]+)",
        ),
        (
            "crlf-dollar-anchor",
            b"# pins\r\nlib=1.0.0\r\nother=2.0.0\r\n",
            b"# pins\r\nlib=1.2.0\r\nother=2.0.0\r\n",
            r"(?m)^lib=([\d.]+)$",
        ),
        (
            "crlf-lookahead-newline",
            b"# pins\r\nlib=1.0.0\r\nother=2.0.0\r\n",
            b"# pins\r\nlib=1.2.0\r\nother=2.0.0\r\n",
            r"lib=([^\n]+)(?=\n)",
        ),
        (
            "crlf-whitespace-and-dotstar",
            b"# pins\r\nlib: 1.0.0\r\nother: 2.0.0\r\n",
            b"# pins\r\nlib: 1.2.0\r\nother: 2.0.0\r\n",
            r"(?m)^lib:\s+(.*)$",
        ),
        (
            "crlf-utf8-bom",
            b"\xef\xbb\xbf# pins\r\nlib == 1.0.0\r\nother == 2.0.0\r\n",
            b"\xef\xbb\xbf# pins\r\nlib == 1.2.0\r\nother == 2.0.0\r\n",
            r"lib == ([\d.]+)",
        ),
    ],
)
def test_plain_release_watch_preserves_line_endings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    before: bytes,
    after: bytes,
    pattern: str,
) -> None:
    work = _make_repo(tmp_path, monkeypatch, {"pins.txt": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/lib"] = "v1.2.0"

    target = {
        "name": "lib",
        "repo": "org/lib",
        "file": "pins.txt",
        "pattern": pattern,
    }
    rc = release_watch([target], client, repo_dir=str(work), base="main")
    assert rc == 0, case
    assert len(client.pulls) == 1

    branch = client.pulls[0].head
    actual = _git_bytes(_origin(work), "show", f"{branch}:pins.txt")
    assert actual == after
    assert _diff_changed_line_counts(_origin(work), "main", branch, "pins.txt") == (1, 1)


def test_plain_release_watch_mixed_line_becomes_equal_to_neighbour(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edited line that ends up identical to a neighbour keeps its own line ending."""
    before = b"lib == 1.0.0\r\nlib == 1.2.0\n"
    after = b"lib == 1.2.0\r\nlib == 1.2.0\n"
    work = _make_repo(tmp_path, monkeypatch, {"pins.txt": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/lib"] = "v1.2.0"

    target = {
        "name": "lib",
        "repo": "org/lib",
        "file": "pins.txt",
        "pattern": r"lib == ([\d.]+)",
    }
    assert release_watch([target], client, repo_dir=str(work), base="main") == 0
    branch = client.pulls[0].head
    actual = _git_bytes(_origin(work), "show", f"{branch}:pins.txt")
    assert actual == after
    assert _diff_changed_line_counts(_origin(work), "main", branch, "pins.txt") == (1, 1)


# ── ReleaseWatchEngine (plan/apply, groups, --no-commit + --publish) ─────────


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            b"alpha = 1.0.0\r\nbeta = 2.0.0\r\nkeep = 9.0.0\r\n",
            b"alpha = 1.1.0\r\nbeta = 2.1.0\r\nkeep = 9.0.0\r\n",
        ),
        (
            b"alpha = 1.0.0\nbeta = 2.0.0\nkeep = 9.0.0\n",
            b"alpha = 1.1.0\nbeta = 2.1.0\nkeep = 9.0.0\n",
        ),
        (
            b"alpha = 1.0.0\r\nbeta = 2.0.0\nkeep = 9.0.0\r\n",
            b"alpha = 1.1.0\r\nbeta = 2.1.0\nkeep = 9.0.0\r\n",
        ),
    ],
)
def test_engine_group_preserves_line_endings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    before: bytes,
    after: bytes,
) -> None:
    work = _make_repo(tmp_path, monkeypatch, {"deps.txt": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/alpha"] = "v1.1.0"
    client.releases["org/beta"] = "v2.1.0"

    targets = {
        "alpha": {
            "name": "alpha",
            "repo": "org/alpha",
            "file": "deps.txt",
            "pattern": r"(?m)^alpha = ([\d.]+)$",
            "group": "stack",
        },
        "beta": {
            "name": "beta",
            "repo": "org/beta",
            "file": "deps.txt",
            "pattern": r"(?m)^beta = ([^\n]+)(?=\n)",
            "group": "stack",
        },
    }
    units = [unit_for_group({"name": "stack", "targets": ["alpha", "beta"]})]
    engine = ReleaseWatchEngine(targets, client, repo_dir=str(work), base="main", mode=MODE_PUSH)
    rc, _ = run_units(units, engine)
    assert rc == 0

    branch = client.pulls[0].head
    assert _git_bytes(_origin(work), "show", f"{branch}:deps.txt") == after
    assert _diff_changed_line_counts(_origin(work), "main", branch, "deps.txt") == (2, 2)


def test_engine_no_commit_then_publish_preserves_crlf(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = b"alpha = 1.0.0\r\nother = 9.0.0\r\n"
    after = b"alpha = 1.5.0\r\nother = 9.0.0\r\n"
    work = _make_repo(tmp_path, monkeypatch, {"deps.txt": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/alpha"] = "v1.5.0"

    targets = {
        "alpha": {
            "name": "alpha",
            "repo": "org/alpha",
            "file": "deps.txt",
            "pattern": r"(?m)^alpha = ([\d.]+)$",
        }
    }
    units = [unit_for_target(targets["alpha"])]
    engine = ReleaseWatchEngine(
        targets, client, repo_dir=str(work), base="main", mode=MODE_NO_COMMIT
    )
    rc, report = run_units(units, engine)
    assert rc == 0
    assert (work / "deps.txt").read_bytes() == after

    pub_rc, _ = publish_report(report, client, repo_dir=str(work))
    assert pub_rc == 0
    branch = client.pulls[0].head
    assert _git_bytes(_origin(work), "show", f"{branch}:deps.txt") == after
    assert _diff_changed_line_counts(_origin(work), "main", branch, "deps.txt") == (1, 1)


# ── release_watch image targets ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("style", "sep_fn"),
    [
        ("crlf", lambda lines: "\r\n".join(lines).encode() + b"\r\n"),
        ("lf", lambda lines: "\n".join(lines).encode() + b"\n"),
        (
            "mixed",
            lambda lines: b"".join(
                (line + ("\r\n" if i % 2 == 0 else "\n")).encode() for i, line in enumerate(lines)
            ),
        ),
    ],
)
def test_release_watch_image_target_preserves_line_endings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    style: str,
    sep_fn,
) -> None:
    before = sep_fn(IMAGE_YAML_LINES)
    expected_lines = [line.replace("app:1.0.0", "app:2.0.0") for line in IMAGE_YAML_LINES]
    after = sep_fn(expected_lines)

    work = _make_repo(tmp_path, monkeypatch, {"deploy.yaml": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/app"] = "v2.0.0"

    target = {
        "name": "app",
        "repo": "org/app",
        "file": "deploy.yaml",
        "image": "ghcr.io/example/app",
        "containers": ["app"],
    }
    rc = release_watch([target], client, repo_dir=str(work), base="main")
    assert rc == 0, style

    branch = client.pulls[0].head
    assert _git_bytes(_origin(work), "show", f"{branch}:deploy.yaml") == after
    assert _diff_changed_line_counts(_origin(work), "main", branch, "deploy.yaml") == (1, 1)


# ── gitops_update ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("style", "sep_fn"),
    [
        ("crlf", lambda lines: "\r\n".join(lines).encode() + b"\r\n"),
        ("lf", lambda lines: "\n".join(lines).encode() + b"\n"),
        (
            "mixed",
            lambda lines: b"".join(
                (line + ("\r\n" if i % 2 == 0 else "\n")).encode() for i, line in enumerate(lines)
            ),
        ),
    ],
)
def test_gitops_update_preserves_line_endings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    style: str,
    sep_fn,
) -> None:
    before = sep_fn(GITOPS_YAML_LINES)
    expected_lines = [line.replace("web:1.0.0", "web:2.0.0") for line in GITOPS_YAML_LINES]
    after = sep_fn(expected_lines)

    work = _make_repo(tmp_path, monkeypatch, {"pod.yaml": before})
    before_sha = git(_origin(work), "rev-parse", "main")

    rc = gitops_update(
        repo_dir=str(work),
        file="pod.yaml",
        kind="Pod",
        image_path="spec.containers.0.image",
        image="registry.example.com/web:2.0.0",
        push=True,
    )
    assert rc == 0, style

    after_sha = git(_origin(work), "rev-parse", "main")
    assert after_sha != before_sha
    assert _git_bytes(_origin(work), "show", "main:pod.yaml") == after
    assert _diff_changed_line_counts(_origin(work), before_sha, after_sha, "pod.yaml") == (1, 1)


def test_gitops_update_already_current_crlf_does_not_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = "\r\n".join(GITOPS_YAML_LINES).encode() + b"\r\n"
    work = _make_repo(tmp_path, monkeypatch, {"pod.yaml": before})
    before_sha = git(_origin(work), "rev-parse", "main")

    rc = gitops_update(
        repo_dir=str(work),
        file="pod.yaml",
        kind="Pod",
        image_path="spec.containers.0.image",
        image="registry.example.com/web:1.0.0",
        push=True,
    )
    assert rc == 0
    assert git(_origin(work), "rev-parse", "main") == before_sha
    assert (work / "pod.yaml").read_bytes() == before


# ── packages.add_changelog_entry ─────────────────────────────────────────────


def test_add_changelog_entry_preserves_crlf(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(b"# CHANGELOG\r\n\r\n## pkg-v0.1.0 (2026-01-01)\r\n\r\n* feat: init (#1)\r\n")
    entry = changelog_entry("pkg-v0.2.0", "fix: keep endings", 2, None, dt.date(2026, 1, 2))
    add_changelog_entry(path, entry)

    assert path.read_bytes() == (
        b"# CHANGELOG\r\n\r\n"
        b"## pkg-v0.2.0 (2026-01-02)\r\n\r\n* fix: keep endings (#2)\r\n\r\n"
        b"## pkg-v0.1.0 (2026-01-01)\r\n\r\n* feat: init (#1)\r\n"
    )


def test_add_changelog_entry_preserves_lf(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(b"# CHANGELOG\n\n## pkg-v0.1.0 (2026-01-01)\n\n* feat: init (#1)\n")
    entry = changelog_entry("pkg-v0.2.0", "fix: keep endings", 2, None, dt.date(2026, 1, 2))
    add_changelog_entry(path, entry)

    assert path.read_bytes() == (
        b"# CHANGELOG\n\n"
        b"## pkg-v0.2.0 (2026-01-02)\n\n* fix: keep endings (#2)\n\n"
        b"## pkg-v0.1.0 (2026-01-01)\n\n* feat: init (#1)\n"
    )


def test_add_changelog_entry_preserves_mixed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = b"# CHANGELOG\r\n\n## pkg-v0.1.0 (2026-01-01)\r\n\r\n* feat: init (#1)\n"
    work = _make_repo(tmp_path, monkeypatch, {"CHANGELOG.md": before})
    path = work / "CHANGELOG.md"
    entry = changelog_entry("pkg-v0.2.0", "fix: keep endings", 2, None, dt.date(2026, 1, 2))
    add_changelog_entry(path, entry)

    # Every original line (all 5) keeps its original ending, and the 4 inserted
    # lines take the dominant ending (\r\n: 3 vs \n: 2), yielding 0 deletions
    # and 4 insertions in git diff.
    assert path.read_bytes() == (
        b"# CHANGELOG\r\n\r\n"
        b"## pkg-v0.2.0 (2026-01-02)\r\n\r\n* fix: keep endings (#2)\r\n"
        b"\n## pkg-v0.1.0 (2026-01-01)\r\n\r\n* feat: init (#1)\n"
    )
    diff = _git_bytes(work, "diff", "--unified=0", "--", "CHANGELOG.md")
    removed = [ln for ln in diff.splitlines() if ln.startswith(b"-") and not ln.startswith(b"---")]
    added = [ln for ln in diff.splitlines() if ln.startswith(b"+") and not ln.startswith(b"+++")]
    assert len(removed) == 0
    assert len(added) == 4


def test_add_changelog_entry_new_file_uses_lf(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "sub" / "CHANGELOG.md"
    entry = changelog_entry("pkg-v0.1.0", "feat: first", 1, None, dt.date(2026, 1, 1))
    add_changelog_entry(path, entry)

    assert path.read_bytes() == (
        b"# CHANGELOG\n\n## pkg-v0.1.0 (2026-01-01)\n\n* feat: first (#1)\n"
    )


def test_engine_multiline_replacement_preserves_mixed_endings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = b"header\r\npin = \r\n  1.0.0\r\nfooter\n"
    after = b"header\r\npin = 2.0.0\r\nfooter\n"
    work = _make_repo(tmp_path, monkeypatch, {"pins.txt": before})
    client = FakeGitHubClient()
    client.origin = str(_origin(work))
    client.releases["org/pin"] = "v2.0.0"

    targets = {
        "pin": {
            "name": "pin",
            "repo": "org/pin",
            "file": "pins.txt",
            "pattern": r"pin = (\s*[\d.]+)",
        }
    }
    units = [unit_for_target(targets["pin"])]
    engine = ReleaseWatchEngine(targets, client, repo_dir=str(work), base="main", mode=MODE_PUSH)
    rc, _ = run_units(units, engine)
    assert rc == 0
    branch = client.pulls[0].head
    assert _git_bytes(_origin(work), "show", f"{branch}:pins.txt") == after


# ── unit tests for deputy.textfile ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("original", "updated", "expected"),
    [
        # Uniform LF, CRLF, CR
        ("a\nb\n", "a\nc\n", "a\nc\n"),
        ("a\r\nb\r\n", "a\nc\n", "a\r\nc\r\n"),
        ("a\rb\r", "a\nc\n", "a\rc\r"),
        # Trailing newline preserved (absent stays absent)
        ("a\r\nb", "a\nc", "a\r\nc"),
        ("a\r\nb\nc", "a\nb\nd", "a\r\nb\nd"),
        # Empty / single-line files
        ("", "", ""),
        ("", "a\n", "a\n"),
        ("a", "b", "b"),
        ("a\r\n", "", ""),
        # Updated containing CRLF against LF original normalizes to LF
        ("a\nb\n", "a\r\nc\r\n", "a\nc\n"),
        # Mixed same-length: edited line becomes identical to neighbour
        ("v = 1\r\nv = 2\n", "v = 2\nv = 2\n", "v = 2\r\nv = 2\n"),
        # Mixed same-length: trailing newline added to final line takes dominant ending
        ("a\r\nb\r\nc\nd", "a\nb\nc\ne\n", "a\r\nb\r\nc\ne\r\n"),
        # Mixed different-length: insert & delete preserve surrounding endings
        ("a\r\nb\nc\r\n", "a\nnew\nb\nc\n", "a\r\nnew\r\nb\nc\r\n"),
        ("a\r\nb\nc\r\n", "a\nc\n", "a\r\nc\r\n"),
        # Mixed different-length: replace expanding 1 line to 2 lines
        ("a\nb\r\nc\n", "a\nb1\nb2\nc\n", "a\nb1\r\nb2\r\nc\n"),
        # Control characters (\f, \u2028) stay inside line bodies, not split as newlines
        ("a\fb\r\nc\u2028d\n", "a\fB\nc\u2028d\n", "a\fB\r\nc\u2028d\n"),
    ],
)
def test_restore_line_endings_cases(original: str, updated: str, expected: str) -> None:
    assert restore_line_endings(original, updated) == expected


def test_restore_line_endings_large_mixed_file_disables_autojunk() -> None:
    """Files over 200 lines with repeated blank lines still align accurately."""
    orig_lines = [f"item-{i}" + ("\r\n" if i % 3 == 0 else "\n") for i in range(240)]
    # Intersperse 60 blank lines (well above SequenceMatcher's 1% autojunk threshold).
    original = "".join(line + ("\r\n" if i % 4 == 0 else "") for i, line in enumerate(orig_lines))
    updated_lf = "inserted\n" + original.replace("\r\n", "\n")
    restored = restore_line_endings(original, updated_lf)
    assert restored.endswith(original)
    assert restored.startswith("inserted\n") or restored.startswith("inserted\r\n")


def test_read_and_write_text_round_trip(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "sample.txt"
    p.write_bytes(b"one\r\ntwo\nthree\r\n")
    assert read_text(p) == "one\ntwo\nthree\n"

    write_text(p, "one\nTWO\nthree\n")
    assert p.read_bytes() == b"one\r\nTWO\nthree\r\n"

    # A second write in the same session still preserves the mixed endings.
    write_text(p, "ONE\nTWO\nthree\n")
    assert p.read_bytes() == b"ONE\r\nTWO\nthree\r\n"


def test_write_text_creates_new_file_with_lf(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "new.txt"
    write_text(p, "line1\nline2\n")
    assert p.read_bytes() == b"line1\nline2\n"


def test_read_text_rejects_invalid_utf8(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "bad.bin"
    p.write_bytes(b"\xff\xfe\r\n")
    with pytest.raises(UnicodeDecodeError):
        read_text(p)
