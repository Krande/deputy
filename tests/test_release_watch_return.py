"""release-watch: every target starts from the base, whatever is uncommitted in the checkout."""

from __future__ import annotations

import functools
import subprocess

import pytest

from deputy.flows import release_watch
from deputy.gitutils import commit_to_branch, run_checked
from deputy.release_watch_plan import (
    MODE_NO_COMMIT,
    MODE_PUSH,
    ReleaseWatchEngine,
    publish_report,
    run_units,
    unit_for_target,
)
from fakes import FakeGitHubClient
from release_repo import git, make_release_repo

FILES = {"pins.txt": "lib==1.0.0\n", "b.txt": "b==1.0.0\n", "lock": "one\n", "other.txt": "one\n"}
PIN_FILES = {"lib": "pins.txt", "b": "b.txt"}
PREFIX = "deputy/release-watch/"


class Run:
    """A repository with a bare origin, and the three ways release-watch commits in it."""

    def __init__(self, repo, how) -> None:
        self.repo, self.how = repo, how
        self.client = FakeGitHubClient()
        self.client.releases = {"owner/lib": "v1.1.0", "owner/b": "v1.1.0"}

    def __call__(self, *names, base="main", commit_fn=None, run="true") -> int:
        targets = [
            {
                "name": name,
                "repo": f"owner/{name}",
                "file": PIN_FILES[name],
                "pattern": rf"{name}==([0-9.]+)",
            }
            for name in names
        ]
        common = {"repo_dir": str(self.repo), "commit_fn": commit_fn}
        if self.how == "plain":
            return release_watch(targets, self.client, base=base, **common)
        for target in targets:
            target["run"] = [run]
        mode = MODE_PUSH if self.how == "engine" else MODE_NO_COMMIT
        by_name = {t["name"]: t for t in targets}
        engine = ReleaseWatchEngine(by_name, self.client, base=base, mode=mode, **common)
        rc, report = run_units([unit_for_target(t) for t in targets], engine)
        if self.how == "publish":
            assert rc == 0
            rc, report = publish_report(report, self.client, **common)
        return rc

    def write(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.repo / name).read_text(encoding="utf-8")

    def stage_and_edit(self, name="lock"):
        self.write(name, "STAGED\n")
        git(self.repo, "add", name)
        self.write(name, "STAGED\nAGAIN\n")

    def pushed(self, start="main") -> dict[str, list[str]]:
        """Each bump branch on the origin -> the files it changes."""
        refs = git(self.repo, "ls-remote", "--heads", "origin", f"{PREFIX}*").splitlines()
        return {
            ref.rsplit("/", 1)[1]: git(self.repo, "diff", "--name-only", start, sha).split()
            for sha, ref in (line.split("\t") for line in refs)
        }

    def prs(self):
        return [pr.head.removeprefix(PREFIX) for pr in self.client.pulls]

    def head(self):
        return git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")

    def status(self):
        return git(self.repo, "status", "--porcelain").splitlines()


@pytest.fixture(params=["plain", "engine", "publish"])
def run(request, tmp_path, monkeypatch):
    return Run(make_release_repo(tmp_path, monkeypatch, FILES), request.param)


# ── content that differs from what was committed ──────────────────────────────


@pytest.mark.parametrize("names", [["lib"], ["lib", "b"]], ids=["one", "two"])
def test_a_file_staged_and_edited_again(run, names):
    run.stage_and_edit()
    assert run(*names) == 0
    assert run.prs() == names
    assert run.pushed() == dict([("lib", ["lock", "pins.txt"]), ("b", ["b.txt"])][: len(names)])
    assert git(run.repo, "show", f"{PREFIX}lib:lock") == "STAGED"
    assert run.head() == "main"
    assert run.read("lock") == "STAGED\nAGAIN\n" and run.status() == ["M lock"]


@pytest.mark.parametrize("name", ["new.txt", "nöw [1]*.txt"])
def test_a_new_file_staged_and_edited_again(run, name):
    run.stage_and_edit(name)
    run.stage_and_edit("lock")
    assert run("lib", "b") == 0
    assert run.prs() == ["lib", "b"] and run.pushed()["b"] == ["b.txt"]
    assert git(run.repo, "show", f"{PREFIX}lib:{name}") == "STAGED"
    assert run.head() == "main"
    assert run.read(name) == run.read("lock") == "STAGED\nAGAIN\n"


@pytest.mark.parametrize("ignored", [False, True])
def test_a_file_staged_as_deleted_and_kept(run, ignored):
    git(run.repo, "rm", "-q", "--cached", "lock")
    run.write("lock", "MINE\n")
    if ignored:  # git overwrites an ignored file without a word
        run.write(".git/info/exclude", "lock\n")
    assert run("lib", "b") == 0
    assert run.pushed() == {"lib": ["lock", "pins.txt"], "b": ["b.txt"]}
    assert run.head() == "main" and run.read("lock") == "MINE\n"


def test_only_staged_edits_end_as_before(run):
    run.write("lock", "STAGED\n")
    git(run.repo, "add", "lock")
    git(run.repo, "rm", "-q", "other.txt")
    assert run("lib", "b") == 0
    assert run.pushed() == {"lib": ["lock", "other.txt", "pins.txt"], "b": ["b.txt"]}
    assert run.head() == "main" and run.status() == []


def test_a_failed_push_keeps_the_later_edit_too(run):
    hook = run.repo / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n! git log -1 --format=%s | grep -q lib\n")
    hook.chmod(0o755)
    run.stage_and_edit()
    assert run("lib", "b") == 1
    assert run.prs() == ["b"] and "pins.txt" not in run.pushed()["b"]
    assert run.head() == "main" and run.read("lock") == "STAGED\nAGAIN\n"


# ── where a run starts and ends ───────────────────────────────────────────────


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("edited", [False, True])
def test_a_run_from_elsewhere_ends_on_the_base(run, detached, edited):
    git(run.repo, "checkout", "-q", *(["--detach"] if detached else ["-b", "topic"]))
    if edited:
        run.stage_and_edit()
    assert run("lib", "b") == 0
    assert run.pushed()["b"] == ["b.txt"]
    assert run.head() == "main"


@pytest.mark.parametrize("start", ["topic", "detached", f"{PREFIX}lib"])
def test_without_the_base_every_target_starts_where_the_run_did(run, start):
    git(run.repo, "checkout", "-q", *(["--detach"] if start == "detached" else ["-b", start]))
    run.stage_and_edit()
    assert run("lib", "b", base="absent") == 1
    pushed = run.pushed()
    assert pushed["lib"] == ["lock", "pins.txt"]
    # The engine undoes a failed unit, so the staged edit may be in the index again.
    assert set(pushed["b"]) - {"lock"} == {"b.txt"}
    assert run.head() == ("topic" if start == "topic" else "HEAD")
    assert run.read("lock") == "STAGED\nAGAIN\n"


def test_an_untracked_file_in_the_way_of_the_base(run):
    git(run.repo, "checkout", "-q", "-b", "topic")
    git(run.repo, "rm", "-q", "other.txt")
    git(run.repo, "commit", "-qm", "chore: drop")
    run.write("other.txt", "MINE\n")
    assert run("lib", "b") == 1
    assert run.pushed("topic") == {"lib": ["pins.txt"], "b": ["b.txt"]}
    assert run.head() == "topic" and run.read("other.txt") == "MINE\n"


def test_a_failing_hook_after_the_return_does_not_undo_it(run):
    hook = run.repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\n[ "$(git branch --show-current)" != main ]\n')
    hook.chmod(0o755)
    assert run("lib", "b") == 1
    assert run.pushed() == {"lib": ["pins.txt"], "b": ["b.txt"]}
    assert run.head() == "main"


def test_a_checkout_that_cannot_go_back_stops_the_later_targets(run, capsys):
    def runner(args):
        if "checkout" in args and "-B" not in args:
            raise subprocess.CalledProcessError(128, args)
        return run_checked(args)

    stuck = functools.partial(commit_to_branch, runner=runner)
    assert run("lib", "b", commit_fn=stuck) == 1
    assert run.pushed() == {"lib": ["pins.txt"]} and run.prs() == []
    (line,) = [
        x
        for x in capsys.readouterr().out.splitlines()
        if x.startswith("[b] ") and "ould not leave" in x
    ]
    assert "nothing was committed" in line and "git checkout main" in line
    # Once it is back, the same process goes on.
    git(run.repo, "checkout", "-q", "-f", "main")
    assert run("b") == 0
    assert run.pushed()["b"] == ["b.txt"]
