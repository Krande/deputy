"""release-watch's plan/apply engine: groups, follows, gates, run commands, --json.

The original release-watch flow (:func:`deputy.flows.release_watch`) bumps one
target per PR, straight from "upstream is newer" to an open PR. This engine
splits that into steps a caller can stop between, which is what an outside tool
needs to drive it:

1. **resolve** each target to a :class:`TargetResult` -- from, to, tag, url,
   date, status (``ok`` / ``waiting`` / ``not-newer`` / ``error``) and notes --
   without touching the checkout;
2. **apply** a unit (one group, or one ungrouped target): rewrite the pins, then
   run its ``run`` commands (re-lock, checks); any failure aborts the unit;
3. **commit, push and open/update the PR** for the unit.

``--dry-run`` stops after 1, ``--no-commit`` after 2, a normal run does all
three. ``--publish`` performs only 3, from the JSON a ``--no-commit`` run
printed -- so the half that needs a private network (resolving, re-locking) and
the half that needs push credentials can run on different machines.

Every side effect is injected, as in :mod:`deputy.flows`, so all of it runs under
pytest without a network or a repository.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import os
import pathlib
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .availability import DEFAULT_SUBDIRS, Availability, AvailabilityError
from .config import fill_template
from .github import GitHubClient, GitHubError, Release
from .release_watch import (
    DEFAULT_BRANCH_PREFIX,
    DEFAULT_GROUP_PR_TITLE,
    DEFAULT_LABELS,
    DEFAULT_ON_WAITING,
    DEFAULT_PR_TITLE,
    GROUP_MARKER_TEMPLATE,
    MARKER_TEMPLATE,
    ON_WAITING_CHOICES,
    SOURCE_CHOICES,
    compare_versions,
    env_name,
    find_all_pinned,
    find_pinned,
    is_newer,
    is_prerelease,
    none_found,
    normalize_version,
    oldest_version,
    parse_version,
    pick_latest_tag,
    replace_pinned,
    spec_satisfied,
    target_locations,
)

#: Identifies the JSON document. Bumped only on an incompatible change; fields
#: may be added within a version.
SCHEMA = "deputy.release-watch/1"

MODE_DRY_RUN = "dry-run"
MODE_NO_COMMIT = "no-commit"
MODE_PUSH = "push"
MODE_PUBLISH = "publish"

# How much of a failing command's output travels in the JSON / summary.
OUTPUT_TAIL_CHARS = 6000

#: deputy's own API tokens. ``run`` commands do not get them (nor what a
#: ``token_env`` names) unless the unit's ``run_env`` does: they often install and
#: run the new upstream version, which nobody has reviewed yet.
API_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "DEPUTY_UPSTREAM_TOKEN")

Log = Callable[[str], None]
RunCmd = Callable[[str, str, dict[str, str]], tuple[int, str]]


#: What reading an upstream, the checkout or git can fail with. Each belongs to the
#: target it happened to, and must not keep the others from running.
IO_ERRORS = (
    GitHubError,
    AvailabilityError,
    subprocess.CalledProcessError,
    http.client.HTTPException,
    OSError,
)


class ResolveError(Exception):
    """A target cannot be resolved; the message is the reason, for the report."""


# ── results ──────────────────────────────────────────────────────────────────


@dataclass
class TargetResult:
    name: str
    display: str
    repo: str | None
    source: str
    from_: str | None = None
    to: str | None = None
    tag: str | None = None
    url: str | None = None
    date: str | None = None
    status: str = "not-newer"
    forced: bool = False
    follows: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "repo": self.repo,
            "source": self.source,
            "from": self.from_,
            "to": self.to,
            "tag": self.tag,
            "url": self.url,
            "date": self.date,
            "status": self.status,
            "forced": self.forced,
            "follows": self.follows,
            "notes": list(self.notes),
        }


@dataclass
class Unit:
    """One PR's worth of work: a group, or a single ungrouped target."""

    kind: str  # "group" | "target"
    name: str
    targets: list[str]
    branch: str
    pr_title: str
    labels: list[str]
    run: list[str]
    run_env: list[str]
    on_waiting: str
    pr_body: str
    label_on_update: bool
    marker: str


@dataclass
class UnitResult:
    unit: Unit
    base: str
    status: str = "unchanged"
    title: str = ""
    body: str = ""
    files: list[str] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)
    pr: dict[str, Any] | None = None
    error: str | None = None
    targets: list[TargetResult] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": self.unit.kind,
            "name": self.unit.name,
            "status": self.status,
            "branch": self.unit.branch,
            "base": self.base,
            "title": self.title,
            "body": self.body,
            "labels": list(self.unit.labels),
            "label_on_update": self.unit.label_on_update,
            "files": list(self.files),
            "commands": list(self.commands),
            "pr": self.pr,
            "error": self.error,
            "targets": [t.as_json() for t in self.targets],
        }


# ── units from config ────────────────────────────────────────────────────────


def _str_list(value: object, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, list):
        raise KeyError(f"{what} must be a list of strings")
    return [str(v) for v in value]


def _run_env(table: dict, where: str) -> list[str]:
    value = table.get("run_env", [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise KeyError(f"{where}: run_env must be a list of non-empty strings")
    return list(value)


def _token_env_names(targets: Iterable[dict]) -> set[str]:
    """Every variable a ``token_env`` of ``targets`` names, also in a malformed table."""
    names: set[str] = set()
    for target in targets:
        available = target.get("available")
        if not isinstance(available, dict):
            continue
        conda = available.get("conda")
        for table in [*(conda if isinstance(conda, list) else [conda]), available.get("image")]:
            if isinstance(table, dict) and isinstance(table.get("token_env"), str):
                names.add(table["token_env"])
    return names


def unit_for_group(group: dict, *, branch: str | None = None, title: str | None = None) -> Unit:
    name = group.get("name")
    if not name:
        raise KeyError("a [[release_watch_group]] needs a name")
    targets = _str_list(group.get("targets"), f"group {name!r}: targets")
    if not targets:
        raise KeyError(f"group {name!r}: targets must be a non-empty list")
    on_waiting = group.get("on_waiting", DEFAULT_ON_WAITING)
    if on_waiting not in ON_WAITING_CHOICES:
        raise KeyError(f"group {name!r}: on_waiting must be one of {', '.join(ON_WAITING_CHOICES)}")
    return Unit(
        kind="group",
        name=name,
        targets=targets,
        branch=branch or group.get("branch") or f"{DEFAULT_BRANCH_PREFIX}/{name}",
        pr_title=title or group.get("pr_title", DEFAULT_GROUP_PR_TITLE),
        labels=_str_list(group.get("labels", DEFAULT_LABELS), f"group {name!r}: labels"),
        run=_str_list(group.get("run"), f"group {name!r}: run"),
        run_env=_run_env(group, f"group {name!r}"),
        on_waiting=on_waiting,
        pr_body=group.get("pr_body", ""),
        label_on_update=bool(group.get("label_on_update", True)),
        marker=GROUP_MARKER_TEMPLATE.format(name=name),
    )


def unit_for_target(target: dict, *, branch: str | None = None, title: str | None = None) -> Unit:
    name = target["name"]
    return Unit(
        kind="target",
        name=name,
        targets=[name],
        branch=branch or f"{target.get('branch_prefix', DEFAULT_BRANCH_PREFIX)}/{name}",
        pr_title=title or target.get("pr_title", DEFAULT_PR_TITLE),
        labels=_str_list(target.get("labels", DEFAULT_LABELS), f"target {name!r}: labels"),
        run=_str_list(target.get("run"), f"target {name!r}: run"),
        run_env=_run_env(target, f"target {name!r}"),
        on_waiting="wait",
        pr_body=target.get("pr_body", ""),
        label_on_update=bool(target.get("label_on_update", True)),
        marker=MARKER_TEMPLATE.format(name=name),
    )


def alias_map(targets_by_name: dict[str, dict]) -> dict[str, str]:
    """Every name a ``--pin`` may use -> the target it means."""
    out: dict[str, str] = {}
    for name, t in targets_by_name.items():
        for alias in [name, *_str_list(t.get("aliases"), f"target {name!r}: aliases")]:
            if out.get(alias, name) != name:
                raise KeyError(f"alias {alias!r} names both {out[alias]!r} and {name!r}")
            out[alias] = name
    return out


# ── the engine ───────────────────────────────────────────────────────────────


def _default_run_cmd(cmd: str, cwd: str, env: dict[str, str]) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout or ""


def git_changed_files(repo_dir: str) -> set[str]:
    """Modified, added, deleted and untracked (not ignored) paths, repo-relative."""
    out = subprocess.run(
        ["git", "-C", repo_dir, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout.decode("utf-8")
    paths: set[str] = set()
    entries = out.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        paths.add(path)
        if "R" in status or "C" in status:
            i += 1  # -z puts a rename's source path in the next entry
    return paths


def git_restore(repo_dir: str, paths: Sequence[str]) -> None:
    """Put ``paths`` back as HEAD has them; delete the ones HEAD does not have."""
    for path in paths:
        res = subprocess.run(
            ["git", "-C", repo_dir, "checkout", "HEAD", "--", path],
            check=False,
            capture_output=True,
        )
        if res.returncode != 0:
            # A failed commit may have left it staged, for the next commit to include.
            subprocess.run(
                ["git", "-C", repo_dir, "reset", "-q", "HEAD", "--", path],
                check=False,
                capture_output=True,
            )
            pathlib.Path(repo_dir, path).unlink(missing_ok=True)


def uncommitted_copies(repo_dir: str, paths: Sequence[str]) -> dict[str, bytes]:
    """The content of those ``paths`` that HEAD could not give back.

    Taken before a rewrite: :func:`git_restore` returns a file to HEAD, which would
    lose edits nobody committed, and deletes a file git does not track.
    """
    copies: dict[str, bytes] = {}
    for path in paths:
        committed = all(
            subprocess.run(
                ["git", "-C", repo_dir, *check, "--", path], check=False, capture_output=True
            ).returncode
            == 0
            for check in (("ls-files", "--error-unmatch"), ("diff", "--quiet", "HEAD"))
        )
        full = pathlib.Path(repo_dir, path)
        if not committed and full.is_file():
            copies[path] = full.read_bytes()
    return copies


def put_back(repo_dir: str, copies: dict[str, bytes]) -> None:
    for path, content in copies.items():
        pathlib.Path(repo_dir, path).write_bytes(content)


def _file_state(path: pathlib.Path, *, digest: bool = False) -> tuple[str, bytes, int] | None:
    """What ``path`` is and holds, to compare and to put back; None when absent.

    With ``digest``, a hash stands in for the content: enough to compare.
    """
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return "link", os.fsencode(os.readlink(path)), 0
        if stat.S_ISREG(mode) and digest:
            with path.open("rb") as fh:
                return "file", hashlib.file_digest(fh, "sha256").digest(), stat.S_IMODE(mode)
        if stat.S_ISREG(mode):
            return "file", path.read_bytes(), stat.S_IMODE(mode)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError:
        pass
    # A nested repository, or a file that cannot be read: neither can be copied.
    return "other", b"", 0


class CheckoutSnapshot:
    """The checkout as one unit of a run found it.

    HEAD is not what a file has to be compared with, nor put back to: there may be
    edits nobody committed, and a ``--no-commit`` run starts a unit on top of what the
    earlier ones left. This keeps the state of every file that differs from HEAD; any
    other file is as HEAD has it.

    Without ``commands`` nothing but the pin files gets rewritten, so the untracked
    files are not read. Without ``undo`` no contents are kept, and :meth:`put_back`
    cannot be used.
    """

    def __init__(
        self,
        repo_dir: str,
        pin_files: Iterable[str],
        changed_files: Callable[[str], set[str]],
        restore: Callable[[str, Sequence[str]], None],
        *,
        commands: bool = True,
        undo: bool = True,
    ) -> None:
        self._dir = repo_dir
        self._changed_files = changed_files
        self._restore = restore
        self._undo = undo
        #: What git lists as changed, as of the last :meth:`touched`.
        self.changed = self._dirty = changed_files(repo_dir)
        lines = self._git("rev-parse", "--git-path", "index", "HEAD", check=False).split(b"\n")
        self._index = pathlib.Path(repo_dir, os.fsdecode(lines[0])) if lines[0] else None
        self._head = lines[1:2]
        self._index_content = self._read_index()
        self._index_mtime = self._index.stat().st_mtime_ns if self._index_content else 0
        #: The tracked files among them: these held changes nobody had committed.
        self.edited: set[str] = set()
        if self._index and self._dirty:
            listed = self._git("diff", "--name-only", "--no-renames", "-z", "HEAD")
            self.edited = self._dirty & set(listed.decode("utf-8").split("\0"))
        pins = set(pin_files)
        self._unread = set() if commands else self._dirty - self.edited - pins
        # The pin files are named as well: git does not list one it ignores.
        self.states = {path: self._state(path) for path in (self._dirty | pins) - self._unread}

    def _git(self, *args: str, check: bool = True) -> bytes:
        cmd = ["git", "-C", self._dir, *args]
        return subprocess.run(cmd, check=check, capture_output=True).stdout

    def _read_index(self) -> bytes | None:
        return self._index.read_bytes() if self._index and self._index.exists() else None

    def _state(self, path: str) -> tuple[str, bytes, int] | None:
        return _file_state(pathlib.Path(self._dir, path), digest=not self._undo)

    def touched(self, *, keep_forced: bool = False) -> set[str]:
        """The files whose content is not what it was.

        First puts the index back: what one unit's command staged would otherwise go
        into the next commit, which may be another unit's, and may not be meant for
        any. ``keep_forced`` stages the ignored files again that a command added.
        """
        forced: set[str] = set()
        if self._index_content is not None and self._read_index() != self._index_content:
            if self._git("rev-parse", "HEAD").split(b"\n")[:1] == self._head:
                if keep_forced:
                    forced = self._changed_files(self._dir) - self.states.keys()
                self._index.write_bytes(self._index_content)
                # git reads a file again only if the index is not newer than its entry:
                # otherwise a rewrite of equal size in the same second looks like none.
                os.utime(self._index, ns=(self._index_mtime, self._index_mtime))
            else:
                self._follow_head()
        self.changed = self._changed_files(self._dir)
        forced = {p for p in forced - self.changed if os.path.lexists(os.path.join(self._dir, p))}
        if forced:
            self._git("--literal-pathspecs", "add", "-f", "--", *sorted(forced))
            self.changed |= forced
        return {
            path
            for path in (self.changed | self.states.keys()) - self._unread
            if path not in self.states or self._state(path) != self.states[path]
        }

    def _follow_head(self) -> None:
        """Another commit is checked out: the index and the clean pin files are its own."""
        clean = self.states.keys() - self._dirty
        if clean:
            listed = self._git(
                "ls-tree", "-r", "-z", "--name-only", os.fsdecode(self._head[0]), "--", *clean
            )
            for path in clean & set(listed.decode("utf-8").split("\0")):
                del self.states[path]

    def put_back(self) -> set[str]:
        """Undo every change since; returns the files for which that failed."""
        # Ignore files first: without them a file that was ignored looks like a new one.
        for path in self.touched():
            if pathlib.PurePosixPath(path).name == ".gitignore":
                self._put_back(path)
        for path in self.touched():
            self._put_back(path)
        return self.touched()

    def _put_back(self, path: str) -> None:
        full = pathlib.Path(self._dir, path)
        # An error here shows in what `put_back` returns.
        with contextlib.suppress(OSError):
            if path not in self.states:
                self._restore(self._dir, [path])
                return
            state = self.states[path]
            if state is None:
                full.unlink(missing_ok=True)
                return
            kind, content, mode = state
            full.parent.mkdir(parents=True, exist_ok=True)
            if kind == "link" or full.is_symlink() or not os.access(full, os.W_OK):
                full.unlink(missing_ok=True)
            if kind == "link":
                full.symlink_to(os.fsdecode(content))
            elif kind == "file":
                full.write_bytes(content)
                full.chmod(mode)


def _git_names(repo_dir: str, *what: str) -> set[str]:
    """The files ``git diff <what>`` lists; none when git cannot tell."""
    cmd = ["git", "-C", repo_dir, "diff", "--name-only", "--no-renames", "-z", *what, "--"]
    out = subprocess.run(cmd, check=False, capture_output=True).stdout
    return set(out.decode("utf-8", "replace").split("\0")) - {""}


def _has_edits(repo_dir: str) -> bool:
    cmd = ["git", "-C", repo_dir, "status", "--porcelain", "--untracked-files=no"]
    return bool(subprocess.run(cmd, check=False, capture_output=True).stdout)


def edits_line(unit: str, paths: Iterable[str]) -> str:
    return (
        f"[{unit}] had uncommitted changes before the run, which are part of "
        f"the commit: {', '.join(sorted(paths))}"
    )


class StagedEdits:
    """What is staged beside a unit's ``files``: ``git commit`` takes that along.

    Taken right before the commit, as only the first one after the staging gets it.
    ``unwritten`` says that ``files`` are still as the run found them: then those
    with uncommitted changes, staged or not, count as well.
    """

    def __init__(self, repo_dir: str, files: Iterable[str], *, unwritten: bool = False) -> None:
        self._dir = repo_dir
        self._paths: set[str] = set()
        staged, edited = set(), set()
        if not unwritten:
            staged = _git_names(repo_dir, "--cached", "HEAD")
        elif _has_edits(repo_dir):
            staged = _git_names(repo_dir, "--cached", "HEAD")
            edited = _git_names(repo_dir, "HEAD")
        if staged or edited:
            # git names files from the root of the repository, `files` are below repo_dir.
            cmd = ["git", "-C", repo_dir, "rev-parse", "--show-prefix"]
            out = subprocess.run(cmd, check=False, capture_output=True).stdout
            prefix = os.fsdecode(out).rstrip("\n")
            own = {pathlib.PurePath(os.path.normpath(prefix + f)).as_posix() for f in files}
            self._paths = (staged - own) | (edited & own)
        self._head = ""
        if self._paths:
            cmd = ["git", "-C", repo_dir, "rev-parse", "HEAD"]
            self._head = subprocess.run(
                cmd, check=False, capture_output=True, text=True
            ).stdout.strip()

    def committed_to(self, branch: str) -> list[str]:
        """Those that ``branch`` holds now; none when the commit failed."""
        if not self._paths:
            return []
        return sorted(self._paths & _git_names(self._dir, self._head, f"refs/heads/{branch}"))


def _tail(text: str) -> str:
    return text if len(text) <= OUTPUT_TAIL_CHARS else "…" + text[-OUTPUT_TAIL_CHARS:]


def find_release(client: GitHubClient, repo: str, version: str) -> Release | None:
    """The release (or bare tag) of ``repo`` for ``version``, ``v``-prefixed or not."""
    for tag in (f"v{version}", version):
        rel = client.release_by_tag(repo, tag)
        if rel is not None:
            return rel
    for tag in client.list_tags(repo):
        if parse_version(tag) is not None and normalize_version(tag) == version:
            return client.release_by_tag(repo, tag) or Release(tag)
    return None


class ReleaseWatchEngine:
    def __init__(
        self,
        targets_by_name: dict[str, dict],
        client: GitHubClient,
        *,
        upstream_client: GitHubClient | None = None,
        availability: Availability | None = None,
        repo_dir: str = ".",
        base: str = "main",
        mode: str = MODE_PUSH,
        pins: dict[str, str] | None = None,
        only: bool = False,
        reader: Callable[[str], str] | None = None,
        writer: Callable[[str, str], None] | None = None,
        run_cmd: RunCmd | None = None,
        changed_files: Callable[[str], set[str]] | None = None,
        restore: Callable[[str, Sequence[str]], None] | None = None,
        commit_fn: Callable[..., bool | None] | None = None,
        log: Log | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        from .gitutils import commit_to_branch

        self.targets = targets_by_name
        self.client = client
        self.upstream = upstream_client or client
        self.availability = availability
        self.repo_dir = repo_dir
        self.base = base
        self.mode = mode
        aliases = alias_map(targets_by_name)
        self.pins: dict[str, str] = {}
        for given, version in (pins or {}).items():
            if given not in aliases:
                raise KeyError(
                    f"--pin {given!r}: no [[release_watch]] target or alias by that name"
                )
            if aliases[given] in self.pins:
                raise KeyError(f"--pin names {aliases[given]!r} twice")
            self.pins[aliases[given]] = version
        self.only = only
        self.reader = reader or (lambda p: pathlib.Path(p).read_text(encoding="utf-8"))
        self.writer = writer or (lambda p, text: pathlib.Path(p).write_text(text, encoding="utf-8"))
        self.run_cmd = run_cmd or _default_run_cmd
        self.changed_files = changed_files or git_changed_files
        self.restore = restore or git_restore
        self.commit_fn = commit_fn or commit_to_branch
        self.log = log or print
        self.env = dict(os.environ if env is None else env)
        self._resolved: dict[str, TargetResult] = {}
        self._resolving: list[str] = []
        # Set by run_units. With --no-commit, several units share one checkout.
        self.several_units = False
        self._changed_by: dict[str, str] = {}  # file -> the unit that changed it
        self._bumped_by: dict[str, str] = {}  # target -> the unit that bumped it

    def _path(self, file: str) -> str:
        return str(pathlib.PurePosixPath(self.repo_dir) / file)

    def _git_path(self, file: str) -> str:
        """``file`` as git names it, however the config spells it."""
        return pathlib.PurePath(os.path.relpath(self._path(file), self.repo_dir)).as_posix()

    # ── resolve ──────────────────────────────────────────────────────────────
    def resolve(self, name: str) -> TargetResult:
        if name in self._resolved:
            return self._resolved[name]
        if name in self._resolving:
            cycle = " -> ".join([*self._resolving[self._resolving.index(name) :], name])
            raise ResolveError(f"follows cycle: {cycle}")
        target = self.targets.get(name)
        if target is None:
            raise ResolveError(f"no [[release_watch]] target named {name!r}")
        result = TargetResult(
            name=name,
            display=target.get("display_name", name),
            repo=target.get("repo"),
            source=target.get("source", "github"),
            follows=(target.get("follows") or {}).get("target"),
        )
        self._resolving.append(name)
        try:
            self._resolve_into(target, result)
        except ResolveError as exc:
            result.status = "error"
            result.notes.append(str(exc))
        except (KeyError, ValueError, re.error) as exc:
            result.status = "error"
            result.notes.append(f"config: {exc.args[0] if exc.args else exc}")
        except IO_ERRORS as exc:
            result.status = "error"
            result.notes.append(str(exc))
        finally:
            self._resolving.pop()
        self._resolved[name] = result
        self.log(
            f"[{name}] {result.status}: {result.from_} -> {result.to}"
            + (f" ({'; '.join(result.notes)})" if result.notes else "")
        )
        return result

    def _resolve_into(self, target: dict, r: TargetResult) -> None:
        if target.get("image") is not None:
            raise ResolveError(
                "image targets bump alone: they are not supported in groups, "
                "--json, --pin or --no-commit runs"
            )
        if r.source not in SOURCE_CHOICES:
            raise KeyError(f"source must be one of {', '.join(SOURCE_CHOICES)}")

        # The current pin: every location must match, and the oldest counts.
        pinned: list[str] = []
        for file, pattern in target_locations(target):
            found = find_all_pinned(self.reader(self._path(file)), pattern)
            if not found:
                raise ResolveError(f"pattern did not match anything in {file} (check the pattern)")
            pinned.extend(normalize_version(v) for v in found)
        r.from_ = oldest_version(pinned)

        forced = self.pins.get(r.name)
        if forced == "latest":
            forced = None
        r.forced = forced is not None
        follows = target.get("follows")

        if follows:
            candidate = self._follow(target, follows, forced, r)
        elif self.only and self.pins and r.name not in self.pins:
            r.to = r.from_
            r.notes.append("held: not named by --pin (--only)")
            return
        elif r.source == "conda":
            candidate = self._from_conda(target, forced, r)
        else:
            candidate = self._from_github(target, forced, r)
        if candidate is None:
            return
        r.to = candidate

        if r.forced:
            if candidate == r.from_:
                r.notes.append("already pinned at the requested version")
                return
            if compare_versions(candidate, r.from_) < 0:
                r.notes.append(f"downgrade from {r.from_}: named explicitly by --pin")
        elif not is_newer(candidate, r.from_):
            if compare_versions(candidate, r.from_) < 0:
                r.notes.append(f"{candidate} is older than the pin; not downgrading")
            return

        if target.get("release_url"):
            r.url = fill_template(target["release_url"], version=candidate, name=r.name)

        waiting = self._gates(target, candidate)
        if waiting:
            r.status = "waiting"
            r.notes.extend(waiting)
            return
        r.status = "ok"

    def _from_github(self, target: dict, forced: str | None, r: TargetResult) -> str | None:
        repo = target.get("repo")
        if not repo:
            raise KeyError('needs repo (or source = "conda")')
        if forced is not None:
            rel = find_release(self.upstream, repo, forced)
            if rel is None:
                raise ResolveError(f"{repo} has no release or tag {forced}")
        else:
            rel = self.upstream.latest_release(repo)
            if rel is None or is_prerelease(r.from_):
                tag = pick_latest_tag(self.upstream.list_tags(repo), r.from_)
                if tag is not None and (
                    rel is None
                    or (parse_version(rel.tag_name) is not None and is_newer(tag, rel.tag_name))
                ):
                    rel = (
                        self.upstream.release_by_tag(repo, tag) or Release(tag)
                        if rel is not None or is_prerelease(tag)
                        else Release(tag)
                    )
            if rel is None:
                r.to = r.from_
                r.notes.append(none_found(f"no upstream release or semver tag on {repo}", r.from_))
                return None
        r.tag, r.url, r.date = rel.tag_name, rel.url, rel.date
        return normalize_version(rel.tag_name)

    def _conda_tables(self, target: dict) -> list[dict]:
        conda = (target.get("available") or {}).get("conda")
        if conda is None:
            return []
        tables = conda if isinstance(conda, list) else [conda]
        for t in tables:
            if not isinstance(t, dict) or not t.get("channel") or not t.get("package"):
                raise KeyError("available.conda needs a channel and a package")
        return tables

    def _conda_versions(self, table: dict, package: str) -> dict[str, str | None]:
        if self.availability is None:
            raise ResolveError("no availability checker configured")
        subdirs = tuple(table.get("subdirs") or DEFAULT_SUBDIRS)
        token = self.env.get(table["token_env"], "") if table.get("token_env") else ""
        return self.availability.conda_versions(table["channel"], package, subdirs, token)

    @staticmethod
    def _packages(table: dict) -> list[str]:
        pkgs = table["package"]
        return [pkgs] if isinstance(pkgs, str) else list(pkgs)

    def _from_conda(self, target: dict, forced: str | None, r: TargetResult) -> str | None:
        tables = self._conda_tables(target)
        if not tables:
            raise KeyError('source = "conda" needs an available.conda table')
        table = tables[0]
        package = self._packages(table)[0]
        versions = self._conda_versions(table, package)
        if forced is not None:
            if forced not in versions:
                raise ResolveError(f"{package} {forced} is not on {table['channel']}")
            candidate = forced
        else:
            latest = pick_latest_tag(versions, r.from_)
            if latest is None:
                r.to = r.from_
                r.notes.append(none_found(f"no {package} release on {table['channel']}", r.from_))
                return None
            candidate = latest
        r.date = versions.get(candidate)
        if target.get("repo"):
            # Release notes live with the source; a missing tag is only a note.
            rel = find_release(self.upstream, target["repo"], candidate)
            if rel is not None:
                r.tag, r.url = rel.tag_name, rel.url
                r.date = rel.date or r.date
        return candidate

    def _follow(
        self, target: dict, follows: dict, forced: str | None, r: TargetResult
    ) -> str | None:
        for key in ("target", "file", "pattern"):
            if not follows.get(key):
                raise KeyError(f"follows needs target, file and pattern (missing {key})")
        leader = self.resolve(follows["target"])
        if leader.status == "error":
            raise ResolveError(f"follows {leader.name}, which failed to resolve")
        if not leader.repo:
            raise KeyError(f"follows {leader.name}, which has no repo to read files from")
        moving = leader.status == "ok"
        version = leader.to if moving else leader.from_
        assert version is not None
        tag = leader.tag if moving and leader.tag else None
        if tag is None:
            rel = find_release(self.upstream, leader.repo, version)
            if rel is None:
                raise ResolveError(f"{leader.repo} has no release or tag {version}")
            tag = rel.tag_name

        text = self.upstream.read_file(leader.repo, follows["file"], tag)
        if text is None:
            raise ResolveError(f"{leader.repo}@{tag} has no {follows['file']}")
        derived = find_pinned(text, follows["pattern"])
        if derived is None:
            raise ResolveError(
                f"follows.pattern matched nothing in {leader.repo}@{tag}:{follows['file']}"
            )
        derived = normalize_version(derived)
        r.notes.append(f"{leader.name} {version} ({follows['file']}) says {derived}")
        candidate = forced if forced is not None else derived

        rng = follows.get("range")
        if rng:
            if not rng.get("file") or not rng.get("pattern"):
                raise KeyError("follows.range needs a file and a pattern")
            rtext = self.upstream.read_file(leader.repo, rng["file"], tag)
            spec = find_pinned(rtext, rng["pattern"]) if rtext is not None else None
            if spec is None:
                raise ResolveError(
                    f"follows.range.pattern matched nothing in {leader.repo}@{tag}:{rng['file']}"
                )
            if not spec_satisfied(candidate, spec):
                raise ResolveError(
                    f"{candidate} is outside {leader.name} {version}'s own range {spec!r}"
                )
            r.notes.append(f"{candidate} is within {leader.name} {version}'s range {spec!r}")

        if r.repo:
            rel = find_release(self.upstream, r.repo, candidate)
            if rel is not None:
                r.tag, r.url, r.date = rel.tag_name, rel.url, rel.date
            elif r.forced:
                raise ResolveError(f"{r.repo} has no release or tag {candidate}")
            else:
                r.notes.append(f"{r.repo} has no release or tag {candidate}")
        elif r.source == "conda" and r.forced:
            table = self._conda_tables(target)[0]
            if candidate not in self._conda_versions(table, self._packages(table)[0]):
                raise ResolveError(f"{candidate} is not on {table['channel']}")
        return candidate

    def _gates(self, target: dict, version: str) -> list[str]:
        """Why ``version`` cannot be pinned yet; empty when every gate passes."""
        avail = target.get("available") or {}
        waiting: list[str] = []
        for table in self._conda_tables(target):
            for package in self._packages(table):
                if version not in self._conda_versions(table, package):
                    waiting.append(f"{package} {version} is not on {table['channel']} yet")
        image = avail.get("image")
        if image:
            spec = {"ref": image} if isinstance(image, str) else dict(image)
            if not spec.get("ref"):
                raise KeyError("available.image needs a ref")
            if self.availability is None:
                raise ResolveError("no availability checker configured")
            tag = fill_template(spec.get("tag", "{version}"), version=version)
            token = self.env.get(spec["token_env"], "") if spec.get("token_env") else ""
            if not self.availability.image_exists(spec["ref"], tag, token):
                waiting.append(f"{spec['ref']}:{tag} does not exist yet")
        return waiting

    # ── units ────────────────────────────────────────────────────────────────
    def process(self, unit: Unit) -> UnitResult:
        res = UnitResult(unit=unit, base=self.base)
        try:
            res.targets = [self.resolve(n) for n in unit.targets]
        except ResolveError as exc:
            res.status, res.error = "error", str(exc)
            return res

        failed = [t for t in res.targets if t.status == "error"]
        if failed:
            res.status = "error"
            res.error = "; ".join(f"{t.name}: {t.notes[-1]}" for t in failed)
            self.log(f"[{unit.name}] error: {res.error}")
            return res

        waiting = [t for t in res.targets if t.status == "waiting"]
        moving = [t for t in res.targets if t.status == "ok"]
        if waiting and unit.on_waiting == "wait":
            for t in moving:
                t.notes.append(
                    "ready, but the group waits for " + ", ".join(w.name for w in waiting)
                )
            res.status = "waiting"
            self.log(f"[{unit.name}] waiting for {', '.join(w.name for w in waiting)}")
            return res
        for t in waiting:
            t.notes.append(f"held at {t.from_} until it is available")
        if not moving:
            res.status = "waiting" if waiting else "unchanged"
            self.log(f"[{unit.name}] nothing to bump")
            return res

        res.title = self._title(unit, moving)
        res.body = render_unit_body(unit, res.targets)
        res.status = "changed"
        rewritten = self._files_of(moving)
        res.files = rewritten

        if self.mode == MODE_DRY_RUN:
            self.log(f"[{unit.name}] would bump on {unit.branch}: {res.title} (dry-run)")
            return res

        if self.mode == MODE_NO_COMMIT and self.several_units:
            self._apply_apart(unit, res, moving)
            return res

        pins = {self._git_path(file) for file in rewritten}
        snapshot: CheckoutSnapshot | None = None
        try:
            texts = self._rewritten(moving)
            snapshot = CheckoutSnapshot(
                self.repo_dir,
                pins,
                self.changed_files,
                self.restore,
                commands=bool(unit.run),
                undo=self.mode == MODE_PUSH,
            )
            self._write(unit, texts)
            self._run_commands(unit, res)
            touched = snapshot.touched(keep_forced=True) - pins
            touched -= self._left_out(unit, snapshot, touched)
            res.files = rewritten + sorted(touched & snapshot.changed)
            self._note_edits(unit, res, snapshot)
        except (ResolveError, ValueError, *IO_ERRORS) as exc:
            res.status, res.error = "error", str(exc)
            if self.mode == MODE_PUSH and snapshot is not None:
                # Leave nothing behind for the next unit's branch to pick up.
                self._put_back(res, snapshot, pins)
            self.log(f"[{unit.name}] error: {res.error}")
            return res

        if self.mode == MODE_NO_COMMIT:
            self.log(f"[{unit.name}] applied, not committed (--no-commit)")
            return res
        self._publish(res)
        if res.status == "error":
            self._put_back(res, snapshot, pins)
        return res

    def _left_out(self, unit: Unit, snapshot: CheckoutSnapshot, touched: set[str]) -> set[str]:
        """Those of ``touched`` that were there before the run and that git does not track."""
        # What an earlier unit of this run made is untracked too, but not left out.
        left_out = (touched & snapshot.states.keys()) - snapshot.edited - self._changed_by.keys()
        if left_out:
            self.log(
                f"[{unit.name}] not for the commit, untracked before the run: "
                + ", ".join(sorted(left_out))
            )
        return left_out

    def _note_edits(self, unit: Unit, res: UnitResult, snapshot: CheckoutSnapshot) -> None:
        """Say which of the unit's files bring along changes that are not the run's."""
        files = {self._git_path(file) for file in res.files}
        edited = files & snapshot.edited
        if edited:
            # A command may have taken the edits back: then the commit has none.
            edited &= _git_names(self.repo_dir, "HEAD")
        if edited:
            self.log(edits_line(unit.name, edited))
            res.body = name_edits(res.body, sorted(edited))

    @staticmethod
    def _put_back(res: UnitResult, snapshot: CheckoutSnapshot, pins: Iterable[str]) -> set[str]:
        """Undo the unit; what that failed for is returned, and added to the error."""
        try:
            left = snapshot.put_back()
        except IO_ERRORS as exc:
            left = set(pins)
            res.error = f"{res.error}\nputting the files back failed: {exc}"
        if left:
            res.error = f"{res.error}\nnot put back: {', '.join(sorted(left))}"
        return left

    def _apply_apart(self, unit: Unit, res: UnitResult, moving: list[TargetResult]) -> None:
        """Rewrite and run ``unit`` in a checkout it shares with the run's other units.

        ``--publish`` commits whole files, so each may hold one unit's change only: a
        unit that changes a file an earlier one changed is an error, and a unit that
        ends in an error is undone.
        """
        label = f"{unit.kind} {unit.name!r}"
        pin_files = {file: self._git_path(file) for file in res.files}
        snapshot: CheckoutSnapshot | None = None
        try:
            texts = self._rewritten(moving)
            self._refuse_shared_pins(moving, texts)
            snapshot = CheckoutSnapshot(
                self.repo_dir,
                pin_files.values(),
                self.changed_files,
                self.restore,
                commands=bool(unit.run),
            )
            self._write(unit, texts)
            self._run_commands(unit, res)
            touched = snapshot.touched()
            touched -= self._left_out(unit, snapshot, touched - set(pin_files.values()))
            shared = sorted(touched & self._changed_by.keys())
            if shared:
                raise self._shared_file_error(shared[0])
        except (ResolveError, ValueError, *IO_ERRORS) as exc:
            res.status, res.error = "error", str(exc)
            if snapshot is not None:
                for path in self._put_back(res, snapshot, pin_files.values()):
                    self._changed_by.setdefault(path, label)
            self.log(f"[{unit.name}] error: {res.error}")
            return
        self._changed_by.update(dict.fromkeys(touched, label))
        self._bumped_by.update({t.name: label for t in moving})
        # Only what this unit changed: a later one may change the other pin files.
        res.files = [file for file, path in pin_files.items() if path in touched]
        res.files += sorted((touched & snapshot.changed) - set(pin_files.values()))
        self._note_edits(unit, res, snapshot)
        self.log(f"[{unit.name}] applied, not committed (--no-commit)")

    def _refuse_shared_pins(self, moving: list[TargetResult], texts: dict[str, str]) -> None:
        for t in moving:
            for file, _ in target_locations(self.targets[t.name]):
                path = self._git_path(file)
                owner = self._changed_by.get(path)
                # A target the owner bumped already has nothing left to rewrite here.
                if owner and (file in texts or self._bumped_by.get(t.name) == owner):
                    raise self._shared_file_error(path)

    def _shared_file_error(self, path: str) -> ResolveError:
        return ResolveError(
            f"{path} was already changed by {self._changed_by[path]} in this --no-commit run, "
            "and publishing could not tell the two changes apart: put the targets in one group, "
            "or run the units one at a time (--group / --target)"
        )

    @staticmethod
    def _title(unit: Unit, moving: list[TargetResult]) -> str:
        summary = ", ".join(f"{t.display} {t.to}" for t in moving)
        version = moving[0].to if len(moving) == 1 else ""
        return fill_template(unit.pr_title, name=unit.name, summary=summary, version=version or "")

    def _files_of(self, moving: list[TargetResult]) -> list[str]:
        files: list[str] = []
        for t in moving:
            for file, _ in target_locations(self.targets[t.name]):
                if file not in files:
                    files.append(file)
        return files

    def _rewritten(self, moving: list[TargetResult]) -> dict[str, str]:
        """The new text of each file the bump changes; writes nothing."""
        # Fresh reads, applied in turn: several targets may share a file.
        texts: dict[str, str] = {}
        changed: list[str] = []
        for t in moving:
            assert t.to is not None
            for file, pattern in target_locations(self.targets[t.name]):
                if file not in texts:
                    texts[file] = self.reader(self._path(file))
                if find_pinned(texts[file], pattern) is None:
                    raise ResolveError(f"{t.name}: pattern no longer matches in {file}")
                # A bump never lowers a pin; --pin sets every one, a downgrade included.
                texts[file], count = replace_pinned(
                    texts[file], pattern, t.to, only_older=not t.forced
                )
                if count and file not in changed:
                    changed.append(file)
        return {file: texts[file] for file in changed}

    def _write(self, unit: Unit, texts: dict[str, str]) -> None:
        for file, text in texts.items():
            self.writer(self._path(file), text)
        self.log(f"[{unit.name}] rewrote {', '.join(texts)}")

    def _command_env(self, unit: Unit) -> dict[str, str]:
        """deputy's environment without the tokens ``unit.run_env`` does not name."""
        tokens = {*API_TOKEN_VARS, *_token_env_names(self.targets.values())}
        withheld = tokens - set(unit.run_env)
        names = sorted(name for name in withheld if self.env.get(name))
        if names:
            self.log(
                f"[{unit.name}] not passed to the run commands: {', '.join(names)} "
                "(to pass one on, name it in run_env in deputy.toml)"
            )
        return {name: value for name, value in self.env.items() if name not in withheld}

    def _run_commands(self, unit: Unit, res: UnitResult) -> None:
        if not unit.run:
            return
        env = self._command_env(unit)
        for t in res.targets:
            version = t.to if t.status == "ok" else t.from_
            env[env_name("DEPUTY_VERSION", t.name)] = version or ""
        with tempfile.TemporaryDirectory(prefix="deputy-run-") as tmp:
            env["DEPUTY_TMPDIR"] = tmp
            for cmd in unit.run:
                self.log(f"[{unit.name}] $ {cmd}")
                rc, output = self.run_cmd(cmd, self.repo_dir, env)
                if output:
                    self.log(output.rstrip("\n"))
                res.commands.append({"cmd": cmd, "returncode": rc, "output": _tail(output)})
                if rc != 0:
                    raise ResolveError(
                        f"command failed (exit {rc}): {cmd}\n{_tail(output).rstrip()}"
                    )

    def _publish(self, res: UnitResult) -> None:
        unit = res.unit
        try:
            staged = StagedEdits(self.repo_dir, res.files)
            try:
                committed = self.commit_fn(
                    self.repo_dir,
                    unit.branch,
                    list(res.files),
                    res.title,
                    base=self.base,
                    push=True,
                )
            finally:
                # Also after an error: the commit may have been made, and pushed.
                edits = staged.committed_to(unit.branch)
                if edits:
                    self.log(edits_line(unit.name, edits))
                    res.files = [*res.files, *edits]
                    res.body = name_edits(res.body, edits)
            if committed is False:
                # The commit already holds these versions; no branch was pushed.
                res.status, res.title, res.body, res.files = "unchanged", "", "", []
                self.log(f"[{unit.name}] nothing to commit; no PR asked for")
                return
            res.pr = open_or_update_pr(
                self.client,
                branch=unit.branch,
                base=self.base,
                title=res.title,
                body=res.body,
                labels=unit.labels,
                label_on_update=unit.label_on_update,
            )
        except (ValueError, *IO_ERRORS) as exc:
            res.status, res.error = "error", f"publishing failed: {exc}"
            self.log(f"[{unit.name}] {res.error}")
            return
        self.log(f"[{unit.name}] {res.pr['action']} PR #{res.pr['number']}")


def open_or_update_pr(
    client: GitHubClient,
    *,
    branch: str,
    base: str,
    title: str,
    body: str,
    labels: list[str],
    label_on_update: bool = True,
) -> dict[str, Any]:
    """Open the PR from ``branch``, or update the open one; returns number/url/action."""
    existing = client.find_open_pr(branch)
    if existing is not None:
        client.update_pull_request(existing.number, title=title, body=body)
        number, url, action = existing.number, existing.url, "updated"
    else:
        pr = client.create_pull_request(head=branch, base=base, title=title, body=body)
        number, url, action = pr.number, pr.url, "opened"
    if labels and (action == "opened" or label_on_update):
        client.add_labels(number, labels)
    return {"number": number, "url": url or None, "action": action}


# ── rendering ────────────────────────────────────────────────────────────────


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


EDITS_NOTE = "\nHad uncommitted changes before the run, which are part of the commit:\n\n"
BODY_FOOTER = "\n_Opened automatically by `deputy release-watch`._\n"


def name_edits(body: str, paths: Iterable[str]) -> str:
    """``body`` with ``paths`` in its list of files that had uncommitted changes."""
    items = "".join(f"- `{_md_cell(path)}`\n" for path in paths)
    if EDITS_NOTE in body:
        return body.replace(EDITS_NOTE, EDITS_NOTE + items, 1)
    text, footer, rest = body.rpartition(BODY_FOOTER)
    return f"{text if footer else rest}{EDITS_NOTE}{items}{footer}{rest if footer else ''}"


def render_unit_body(unit: Unit, targets: list[TargetResult]) -> str:
    """The bump PR's body: a table of every target in the unit, then notes."""
    lines = [unit.marker, ""]
    lines += ["| Target | From | To | Release |", "| --- | --- | --- | --- |"]
    for t in targets:
        if t.status == "ok":
            to = f"**{t.to}**"
            release = f"[{t.tag or t.to}]({t.url})" if t.url else (t.tag or "")
        elif t.status == "waiting":
            to = f"{t.from_} (waiting for {t.to})"
            release = ""
        else:
            to = "unchanged"
            release = ""
        lines.append(f"| `{t.name}` | {t.from_} | {to} | {release} |")
    notes = [f"- `{t.name}`: {_md_cell(n)}" for t in targets for n in t.notes]
    if notes:
        lines += ["", *notes]
    if unit.run:
        lines += ["", "Checked before the commit with:", ""]
        lines += [f"- `{cmd}`" for cmd in unit.run]
    if unit.pr_body:
        lines += ["", unit.pr_body.strip()]
    return "\n".join(lines) + "\n" + BODY_FOOTER


def render_summary(report: dict[str, Any]) -> str:
    """A Markdown rendering of a report, for a CI job summary."""
    out = [f"## deputy release-watch ({report['mode']})", ""]
    for u in report["units"]:
        out.append(f"### {u['kind']} `{u['name']}`: {u['status']}")
        out.append("")
        if u.get("title"):
            out.append(f"**{_md_cell(u['title'])}** on `{u['branch']}`")
            out.append("")
        if u.get("pr"):
            pr = u["pr"]
            out.append(
                f"PR #{pr['number']} {pr['action']}" + (f": {pr['url']}" if pr["url"] else "")
            )
            out.append("")
        out += ["| Target | From | To | Status | Notes |", "| --- | --- | --- | --- | --- |"]
        for t in u["targets"]:
            link = (
                f"[{t['to']}]({t['url']})" if t.get("url") and t.get("to") else (t.get("to") or "")
            )
            notes = "<br>".join(_md_cell(n) for n in t["notes"])
            out.append(f"| `{t['name']}` | {t['from'] or ''} | {link} | {t['status']} | {notes} |")
        out.append("")
        if u.get("error"):
            first, _, rest = u["error"].partition("\n")
            out.append(f"**Error:** {_md_cell(first)}")
            if rest:
                out += [
                    "",
                    "<details><summary>output</summary>",
                    "",
                    "```",
                    rest,
                    "```",
                    "",
                    "</details>",
                ]
            out.append("")
    return "\n".join(out) + "\n"


def make_report(mode: str, results: list[UnitResult]) -> dict[str, Any]:
    return {"schema": SCHEMA, "mode": mode, "units": [r.as_json() for r in results]}


def report_rc(report: dict[str, Any]) -> int:
    return 1 if any(u["status"] == "error" for u in report["units"]) else 0


# ── entry points ─────────────────────────────────────────────────────────────


def run_units(units: list[Unit], engine: ReleaseWatchEngine) -> tuple[int, dict[str, Any]]:
    """Process every unit; return (exit code, report)."""
    engine.several_units = len(units) > 1
    results = [engine.process(u) for u in units]
    report = make_report(engine.mode, results)
    return report_rc(report), report


def publish_report(
    report: dict[str, Any],
    client: GitHubClient,
    *,
    repo_dir: str = ".",
    commit_fn: Callable[..., bool | None] | None = None,
    log: Log | None = None,
) -> tuple[int, dict[str, Any]]:
    """Commit, push and open/update the PR for each ``changed`` unit of ``report``.

    ``report`` is what a ``--no-commit --json`` run printed; the files it lists
    must already be in ``repo_dir`` as that run left them (copied over when the
    two halves run on different machines). A unit that errored is refused, so a
    failed re-lock never reaches a PR. A ``changed`` unit whose files hold no change
    here is an error: nothing was pushed that a PR could be opened from.
    """
    from .gitutils import commit_to_branch

    if report.get("schema") != SCHEMA:
        raise ValueError(f"not a {SCHEMA} report (schema={report.get('schema')!r})")
    if report.get("mode") != MODE_NO_COMMIT:
        raise ValueError(f"--publish takes a --no-commit report, got mode {report.get('mode')!r}")
    commit_fn = commit_fn or commit_to_branch
    log = log or print
    units = []
    for u in report["units"]:
        u = dict(u)
        units.append(u)
        if u["status"] != "changed":
            log(f"[{u['name']}] {u['status']}: nothing to publish")
            continue
        try:
            staged = StagedEdits(repo_dir, u["files"])
            try:
                committed = commit_fn(
                    repo_dir, u["branch"], list(u["files"]), u["title"], base=u["base"], push=True
                )
            finally:
                edits = staged.committed_to(u["branch"])
                if edits:
                    log(edits_line(u["name"], edits))
                    u["files"] = [*u["files"], *edits]
                    u["body"] = name_edits(u["body"], edits)
            if committed is False:
                raise ValueError(
                    f"the report calls {u['name']!r} changed, but its files hold no change "
                    f"in this checkout ({', '.join(u['files']) or 'none listed'}); "
                    "nothing was pushed and no PR asked for"
                )
            u["pr"] = open_or_update_pr(
                client,
                branch=u["branch"],
                base=u["base"],
                title=u["title"],
                body=u["body"],
                labels=list(u["labels"]),
                label_on_update=bool(u.get("label_on_update", True)),
            )
        except (ValueError, *IO_ERRORS) as exc:
            u["status"], u["error"] = "error", f"publishing failed: {exc}"
            log(f"[{u['name']}] {u['error']}")
            continue
        log(f"[{u['name']}] {u['pr']['action']} PR #{u['pr']['number']}")
    out = {"schema": SCHEMA, "mode": MODE_PUBLISH, "units": units}
    return report_rc(out), out
