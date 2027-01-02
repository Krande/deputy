"""Small git helpers used by the flows (injectable runner for tests)."""

from __future__ import annotations

import contextlib
import os
import pathlib
import subprocess
from collections.abc import Callable, Sequence

Runner = Callable[[Sequence[str]], object]


def run_checked(args: Sequence[str]) -> object:
    """``subprocess.run`` that RAISES on a non-zero exit.

    The default runner, and it did not used to be. `Runner` returns ``object``
    and every call site discards it, so a failing git command was invisible:
    the process printed git's error to the log and deputy carried on as if the
    command had worked.

    That is not theoretical. A `git push` rejected with "stale info" left
    release-watch believing it had pushed, so it asked GitHub to open a PR from
    a branch that was never pushed and died on an unhandled `HTTP 422` several
    frames away from the actual failure. The traceback named `urllib`; the fault
    was two commands earlier.
    """
    return subprocess.run(args, check=True)


def seed_title_commit(title: str, runner: Runner = run_checked) -> None:
    """Create an empty commit carrying the PR title.

    The PR-review version calc runs on the base ref, where the PR's own commits
    aren't present yet. Seeding the title as a conventional commit lets
    semantic-release preview what the merge would release. Raises when git fails:
    without the commit, the preview would be of the base branch alone.
    """
    runner(["git", "config", "user.email", "pr-review-bot@users.noreply.github.com"])
    runner(["git", "config", "user.name", "pr-review-bot"])
    runner(["git", "commit", "--allow-empty", "-m", title])


def _nothing_staged(cwd: str, runner: Runner) -> bool:
    """Is the index empty relative to HEAD?

    `git diff --cached --quiet` exits 0 when there is NO difference, so success
    here means there is nothing to commit -- the inversion is git's, not ours.

    This exists because making the runner strict would otherwise turn a benign
    case into a failure. `gitops-update` writes the patched file and commits
    unconditionally, so setting an image to the value it already has stages
    nothing and `git commit` exits non-zero. That used to be swallowed along
    with everything else. Swallowing it was wrong, but so is failing on it: the
    honest answer is that there was nothing to do.
    """
    try:
        runner(["git", "-C", cwd, "diff", "--cached", "--quiet"])
    except subprocess.CalledProcessError:
        return False
    return True


def commit_and_push(
    cwd: str,
    paths: Sequence[str],
    message: str,
    *,
    push: bool = True,
    runner: Runner = run_checked,
) -> None:
    """Stage ``paths``, commit with ``message``, and (optionally) push, all in
    ``cwd``. Used by the gitops-update flow against a checked-out gitops repo;
    the deploy-key auth is set up by the workflow's checkout step, exactly like
    the release tagger relies on SOURCE_KEY.
    """
    runner(["git", "-C", cwd, "config", "user.email", "deputy-bot@users.noreply.github.com"])
    runner(["git", "-C", cwd, "config", "user.name", "deputy"])
    runner(["git", "-C", cwd, "add", *paths])
    if _nothing_staged(cwd, runner):
        print("nothing to commit: the file already holds this value")
        return
    runner(["git", "-C", cwd, "commit", "-m", message])
    if push:
        runner(["git", "-C", cwd, "push"])


def _git_output(cwd: str, *args: str) -> str | None:
    """What a git query prints, or None when git answers it with a failure."""
    res = subprocess.run(["git", "-C", cwd, *args], check=False, capture_output=True, text=True)
    return res.stdout.rstrip("\n") if res.returncode == 0 else None


class CheckoutNotRestoredError(RuntimeError):
    """A change failed and is still, or partly, in the checkout, the index or the branch."""


class CheckoutState:
    """The branch tip, the index and one file, as they are before that file is changed.

    :meth:`restore` takes a change back that could not be committed or pushed. It
    returns to this state and not to HEAD's, so that edits nobody committed survive,
    staged or not. The index is kept whole because a hook may stage other files too.
    """

    def __init__(self, cwd: str, path: str) -> None:
        self._cwd = cwd
        self._file = pathlib.Path(cwd, path)
        self._content = self._file.read_bytes() if self._file.is_file() else None
        self._head = self._current_head()
        # Asked of git: in a linked worktree the index is not in <cwd>/.git.
        index = _git_output(cwd, "rev-parse", "--git-path", "index")
        self._index = pathlib.Path(cwd, index) if index else None
        self._index_content = self._read_index()

    def _current_head(self) -> str | None:
        return _git_output(self._cwd, "rev-parse", "--verify", "--quiet", "HEAD")

    def _read_index(self) -> bytes | None:
        return self._index.read_bytes() if self._index and self._index.is_file() else None

    def restore(self) -> None:
        """Raises ``CalledProcessError`` or ``OSError`` when something cannot be put back."""
        if self._current_head() != self._head:
            # Neither command touches the index or the files. A branch without a
            # commit has nothing to be reset to, so its first commit goes with the ref.
            back = ["reset", "--soft", self._head] if self._head else ["update-ref", "-d", "HEAD"]
            run_checked(["git", "-C", self._cwd, *back])
        self._restore_index()
        if self._content is not None and self._file.read_bytes() != self._content:
            self._file.write_bytes(self._content)

    def _restore_index(self) -> None:
        if self._index is None or self._read_index() == self._index_content:
            return
        # git's own way of replacing the index; fails if another process holds the lock.
        lock = self._index.with_name(self._index.name + ".lock")
        with lock.open("xb") as fh:
            fh.write(self._index_content or b"")
        if self._index_content is None:
            self._index.unlink()
            lock.unlink()
        else:
            os.replace(lock, self._index)


#: Checkouts that could not leave the commit made in them -> that commit.
_STUCK: dict[str, str] = {}


def _changes(cwd: str, *what: str) -> dict[str, str]:
    """The files ``git diff <what>`` lists, each with its status letter."""
    cmd = ["git", "-C", cwd, "diff", "--name-status", "--no-renames", "-z", *what, "--"]
    fields = os.fsdecode(subprocess.run(cmd, check=False, capture_output=True).stdout).split("\0")
    return dict(zip(fields[1::2], fields[::2], strict=False))


def _let_go_of_edits(cwd: str, start: str, added: Sequence[str], runner: Runner) -> bool:
    """Make the files whose content is not the one just committed ordinary edits of ``start``.

    Such a file was staged and then edited again, or staged as deleted and kept. git
    refuses to leave the commit with it, or overwrites it when it is an ignored one.
    HEAD moves to a commit without these files, which no branch gets; the files
    themselves are not touched. Returns whether there were any. The ``added`` files
    were committed as they are, so a commit of these alone needs no closer look.
    """
    committed = _changes(cwd, start, "HEAD")
    if committed.keys() <= set(added):
        return False
    edited = committed.keys() & _changes(cwd).keys()
    deleted = [path for path, status in committed.items() if status == "D"]
    if deleted:
        root = _git_output(cwd, "rev-parse", "--show-toplevel") or cwd
        full = {path: os.path.join(root, path) for path in deleted}
        edited |= {p for p in deleted if os.path.isfile(full[p]) or os.path.islink(full[p])}
    if not edited:
        return False
    specs = [f":(top,literal){path}" for path in sorted(edited)]
    runner(["git", "-C", cwd, "reset", "-q", start, "--", *specs])
    tree = _git_output(cwd, "write-tree")
    commit = tree and _git_output(cwd, "commit-tree", tree, "-p", "HEAD", "-m", "deputy: return")
    if commit:
        runner(["git", "-C", cwd, "update-ref", "--no-deref", "HEAD", commit])
    return True


def _diff_tree(cwd: str, *revs: str) -> bytes | None:
    """Raw recursive diff-tree output (paths, modes, blobs) for ``revs``, or None on failure."""
    res = subprocess.run(
        [
            "git",
            "-C",
            cwd,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--raw",
            "--no-renames",
            "-z",
            *revs,
        ],
        check=False,
        capture_output=True,
    )
    return res.stdout if res.returncode == 0 else None


def _same_change(cwd: str, branch: str) -> bool:
    """Does ``origin/<branch>`` already carry the exact same change as ``HEAD``?

    Compares paths, modes and blobs only, so a repeat run for the same version
    (including after the base moved in unrelated files, or with a different commit
    message) does not force-push a new commit and restart CI. Uses the merge-base
    when history is present (catching extra commits or a branch already merged and
    reverted on base), and falls back to the remote commit's own diff in a shallow
    checkout where the base moved on.
    """
    remote = f"refs/remotes/origin/{branch}"
    ours = _diff_tree(cwd, "HEAD")
    if not ours:
        return False
    base = _git_output(cwd, "merge-base", "HEAD^", remote)
    theirs = _diff_tree(cwd, base, remote) if base else _diff_tree(cwd, remote)
    return bool(theirs) and theirs == ours


def commit_to_branch(
    cwd: str,
    branch: str,
    paths: Sequence[str],
    message: str,
    *,
    base: str = "main",
    push: bool = True,
    runner: Runner = run_checked,
) -> bool:
    """Create/reset ``branch``, stage ``paths``, commit, (optionally) push it, and
    return the checkout to ``base``.

    Returns whether it committed. ``False`` means ``paths`` held no change, so
    nothing was pushed either, and there may be no such branch to open a PR from.
    When ``origin/<branch>`` already holds the exact same change (by paths, modes
    and blobs), the push is skipped and ``True`` is still returned so the caller
    can open or update a PR for the existing branch.

    Used by the release-watch flow to land a dependency bump on a dedicated,
    per-target branch (one open PR per target). The branch is recreated from the
    current checkout each run (``checkout -B``) and pushed with
    ``--force-with-lease`` so a re-run that finds a still-newer upstream release
    updates the same throwaway bump branch in place rather than piling commits or
    failing on a non-fast-forward. Push auth comes from the workflow checkout,
    the same way the other flows rely on it.

    Returning to ``base`` at the end is what keeps ``release-watch --all`` from
    entangling its targets. ``checkout -B`` branches from wherever HEAD happens
    to be, and HEAD used to be left on the previous target's bump branch -- so
    the second target of a run branched off the first one's commit and carried it
    into its own PR. The observed damage: a PR titled as one target's bump also
    contained an unrelated target's, and merging it landed a bump nobody had
    reviewed under that title.

    A file that was staged and then edited again is committed as staged, and keeps
    the later content in the checkout. When ``base`` cannot be checked out, the
    checkout goes back to where it started and the error is raised. Should that fail
    too, the next call refuses to commit on top of this one's commit (``ValueError``).
    """
    checkout = os.path.realpath(cwd)
    stuck = _STUCK.pop(checkout, None)
    if stuck and _git_output(cwd, "rev-parse", "HEAD") == stuck:
        _STUCK[checkout] = stuck
        raise ValueError(
            f"git could not leave the commit made before this one ({stuck[:10]}), so {branch} "
            f"would contain it too; nothing was committed (`git checkout {base}`, then run again)"
        )
    start, _, start_ref = (
        _git_output(cwd, "rev-parse", "HEAD", "--symbolic-full-name", "HEAD") or ""
    ).partition("\n")
    runner(["git", "-C", cwd, "config", "user.email", "deputy-bot@users.noreply.github.com"])
    runner(["git", "-C", cwd, "config", "user.name", "deputy"])
    # Teach the lease what it is leasing. `--force-with-lease` compares against
    # `refs/remotes/origin/<branch>`, and a CI checkout fetches only the branch
    # it checked out -- so on the second run, when the bump branch DOES exist on
    # the remote, git has nothing to compare against and rejects the push with
    # "stale info". The push then fails for a branch deputy owns and recreates
    # every run, which is exactly the case the lease is meant to allow.
    #
    # Tolerated rather than checked: a first run has no such branch, and "the
    # remote does not have it" is the normal answer, not a failure.
    fetched = False
    with contextlib.suppress(subprocess.CalledProcessError):
        runner(
            [
                "git",
                "-C",
                cwd,
                "fetch",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            ]
        )
        fetched = True
    if not fetched:
        # Clear any stale tracking ref left over from a branch deleted on origin,
        # so `--force-with-lease` does not reject recreating it with "stale info".
        remote_ref = f"refs/remotes/origin/{branch}"
        if _git_output(cwd, "rev-parse", "--verify", "--quiet", remote_ref):
            subprocess.run(
                ["git", "-C", cwd, "update-ref", "-d", remote_ref],
                check=False,
                capture_output=True,
            )
    runner(["git", "-C", cwd, "checkout", "-B", branch])
    # `finally`, not a trailing call: a failed push must still leave the checkout
    # on `base`. Otherwise one target's failure would hand the next target a HEAD
    # on the bump branch -- the very entanglement this restore exists to prevent.
    try:
        runner(["git", "-C", cwd, "add", *paths])
        if _nothing_staged(cwd, runner):
            print(f"nothing to commit on {branch}: the file already holds this value")
            return False
        try:
            runner(["git", "-C", cwd, "commit", "-m", message])
        except subprocess.CalledProcessError:
            # Left in the index, these paths would go into the caller's next commit.
            with contextlib.suppress(subprocess.CalledProcessError):
                runner(["git", "-C", cwd, "reset", "-q", "HEAD", "--", *paths])
            raise
        if push:
            if fetched and _same_change(cwd, branch):
                print(f"{branch}: origin already has this change; skipping push")
            else:
                remote_sha = (
                    _git_output(
                        cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"
                    )
                    if fetched
                    else None
                )
                lease = (
                    f"--force-with-lease=refs/heads/{branch}:{remote_sha}"
                    if remote_sha
                    else "--force-with-lease"
                )
                runner(["git", "-C", cwd, "push", lease, "-u", "origin", branch])
        return True
    finally:
        leave = ["git", "-C", cwd, "checkout"]
        with contextlib.suppress(subprocess.CalledProcessError):
            if start and _let_go_of_edits(cwd, start, paths, runner):
                leave.append("-q")  # no warning about the commit that is left behind
        try:
            runner([*leave, base])
        except subprocess.CalledProcessError:
            # `base` cannot be checked out (no such branch here, say). Going back to
            # where this started serves the same purpose: a caller that carries on
            # with its next target must not branch from this one's commit.
            start_branch = start_ref.removeprefix("refs/heads/")
            back = [start_branch, "--"]
            if start_branch in ("HEAD", branch):  # detached, or the branch that just moved
                back = ["--detach", start]
            with contextlib.suppress(subprocess.CalledProcessError):
                runner([*leave, *(back if start else ["-"])])
            # Asked of git: a failing post-checkout hook fails a checkout that was made.
            head = _git_output(cwd, "rev-parse", "HEAD")
            if head and head != start:
                _STUCK[checkout] = head
            raise


def stage_paths(
    paths: Sequence[str],
    *,
    cwd: str | None = None,
    runner: Runner = run_checked,
) -> None:
    """``git add`` ``paths`` without committing.

    Used by the release flow for files deputy bumps itself (see
    ``[release].version_json``): semantic-release commits whatever is in the
    index, so staging beforehand lands the change in the version commit instead
    of leaving it dirty in the tree.

    Raises ``RuntimeError`` naming the files when git refuses (an ignored file, say):
    the release would otherwise be committed and tagged without them.
    """
    if not paths:
        return
    prefix = ["git", "-C", cwd] if cwd else ["git"]
    try:
        runner([*prefix, "add", "--", *paths])
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"git add failed (exit {exc.returncode}) for {', '.join(paths)}; "
            "this release was not committed or tagged"
        ) from exc
