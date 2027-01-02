"""release-watch: do not push a bump branch whose change is already on origin,
and handle optional capture groups that do not participate in a match.
"""

from __future__ import annotations

import functools
import pathlib

import pytest

from deputy.flows import release_watch
from deputy.github import GitHubError
from deputy.gitutils import commit_to_branch, run_checked
from deputy.release_watch_plan import (
    MODE_NO_COMMIT,
    MODE_PUSH,
    ReleaseWatchEngine,
    publish_report,
    run_units,
    unit_for_group,
    unit_for_target,
)
from fakes import FakeGitHubClient
from release_repo import URL, commit, git, make_release_repo

PREFIX = "deputy/release-watch/"
IMAGE_YAML = (
    "apiVersion: apps/v1\n"
    "kind: Deployment\n"
    "spec:\n"
    "  template:\n"
    "    spec:\n"
    "      containers:\n"
    "        - name: app\n"
    "          image: ghcr.io/owner/app:1.0.0\n"
)
BASE_FILES = {
    "deploy/pins.txt": "# header\nlib==1.0.0\n",
    "deploy/b.txt": "b==1.0.0\n",
    "deploy/other.txt": "one\n",
    "deploy/app.yaml": IMAGE_YAML,
    "top.txt": "alpha\n",
}


class SpyCommit:
    """Wraps ``commit_to_branch`` with a runner that counts real ``git push`` calls."""

    def __init__(self) -> None:
        self.pushes: int = 0
        self.calls: list[list[str]] = []

    def _runner(self, args):
        cmd = list(args)
        self.calls.append(cmd)
        if "push" in cmd:
            self.pushes += 1
        return run_checked(cmd)

    def __call__(self, *args, **kwargs):
        return commit_to_branch(*args, **kwargs, runner=self._runner)

    def reset(self) -> None:
        self.pushes = 0
        self.calls.clear()


class Harness:
    """A real git repository + bare origin, driving every release-watch mode."""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch, mode: str) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.mode = mode
        self.repo = make_release_repo(tmp_path, monkeypatch, BASE_FILES)
        self.client = FakeGitHubClient()
        self.client.releases = {
            "owner/lib": "v1.1.0",
            "owner/b": "v1.1.0",
            "owner/app": "v1.1.0",
        }
        self.spy = SpyCommit()
        self._tick = 0

    @property
    def branch(self) -> str:
        if self.mode == "group":
            return f"{PREFIX}deps"
        if self.mode == "image":
            return f"{PREFIX}app"
        return f"{PREFIX}lib"

    @property
    def pin_file(self) -> str:
        return "deploy/app.yaml" if self.mode == "image" else "deploy/pins.txt"

    def remote_sha(self, branch: str | None = None) -> str:
        ref = f"refs/heads/{branch or self.branch}"
        out = git(self.repo, "ls-remote", "origin", ref)
        return out.split()[0] if out else ""

    def run(self, repo_dir: pathlib.Path | None = None) -> int:
        # Advance commit timestamps each run so a repeat commit always gets a new
        # SHA, matching separate CI runs rather than colliding within one second.
        self._tick += 1
        stamp = f"2027-01-01T00:{self._tick:02d}:00Z"
        self.monkeypatch.setenv("GIT_AUTHOR_DATE", stamp)
        self.monkeypatch.setenv("GIT_COMMITTER_DATE", stamp)
        cwd = str(repo_dir or self.repo)
        if self.mode == "plain":
            target = {
                "name": "lib",
                "repo": "owner/lib",
                "file": "deploy/pins.txt",
                "pattern": r"lib==([0-9.]+)",
            }
            return release_watch([target], self.client, repo_dir=cwd, commit_fn=self.spy)
        if self.mode == "image":
            target = {
                "name": "app",
                "repo": "owner/app",
                "file": "deploy/app.yaml",
                "image": "ghcr.io/owner/app",
                "containers": ["app"],
            }
            return release_watch([target], self.client, repo_dir=cwd, commit_fn=self.spy)
        if self.mode == "group":
            targets = {
                "lib": {
                    "name": "lib",
                    "repo": "owner/lib",
                    "file": "deploy/pins.txt",
                    "pattern": r"lib==([0-9.]+)",
                },
                "b": {
                    "name": "b",
                    "repo": "owner/b",
                    "file": "deploy/b.txt",
                    "pattern": r"b==([0-9.]+)",
                },
            }
            group = {"name": "deps", "targets": ["lib", "b"]}
            engine = ReleaseWatchEngine(
                targets, self.client, repo_dir=cwd, mode=MODE_PUSH, commit_fn=self.spy
            )
            rc, _ = run_units([unit_for_group(group)], engine)
            return rc
        # engine or publish
        target = {
            "name": "lib",
            "repo": "owner/lib",
            "file": "deploy/pins.txt",
            "pattern": r"lib==([0-9.]+)",
            "run": ["true"],
        }
        mode = MODE_PUSH if self.mode == "engine" else MODE_NO_COMMIT
        engine = ReleaseWatchEngine(
            {"lib": target}, self.client, repo_dir=cwd, mode=mode, commit_fn=self.spy
        )
        rc, report = run_units([unit_for_target(target)], engine)
        if self.mode == "publish":
            assert rc == 0
            rc, _ = publish_report(report, self.client, repo_dir=cwd, commit_fn=self.spy)
        return rc

    def set_upstream(self, version: str) -> None:
        key = "owner/app" if self.mode == "image" else "owner/lib"
        self.client.releases[key] = version

    def shallow_clone(self, name: str) -> pathlib.Path:
        git(self.tmp_path, "clone", "-q", "--depth=1", URL, name)
        return self.tmp_path / name


@pytest.fixture(params=["plain", "engine", "publish", "group", "image"])
def harness(request, tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch, request.param)


def test_second_run_does_not_push(harness):
    assert harness.run() == 0
    assert harness.spy.pushes == 1
    first_sha = harness.remote_sha()
    assert first_sha
    assert len(harness.client.pulls) == 1

    harness.spy.reset()
    assert harness.run() == 0
    assert harness.spy.pushes == 0
    assert harness.remote_sha() == first_sha
    assert len(harness.client.pulls) == 1
    assert git(harness.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@pytest.mark.parametrize("other_file", ["top.txt", "deploy/other.txt"])
def test_base_moved_in_another_file_does_not_push(tmp_path, monkeypatch, other_file):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    first_sha = h.remote_sha()

    commit(h.repo, "chore: touch unrelated file", {other_file: "two\n"})

    h.spy.reset()
    assert h.run() == 0
    assert h.spy.pushes == 0
    assert h.remote_sha() == first_sha


def test_base_moved_in_same_file_pushes(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    first_sha = h.remote_sha()

    commit(h.repo, "chore: update header", {"deploy/pins.txt": "# new header\nlib==1.0.0\n"})

    h.spy.reset()
    assert h.run() == 0
    assert h.spy.pushes == 1
    new_sha = h.remote_sha()
    assert new_sha != first_sha
    assert git(h.repo, "show", f"{new_sha}:deploy/pins.txt") == "# new header\nlib==1.1.0"


def test_newer_version_pushes(harness):
    assert harness.run() == 0
    first_sha = harness.remote_sha()

    harness.set_upstream("v1.2.0")
    harness.spy.reset()
    assert harness.run() == 0
    assert harness.spy.pushes == 1
    new_sha = harness.remote_sha()
    assert new_sha != first_sha
    assert "1.2.0" in git(harness.repo, "show", f"{new_sha}:{harness.pin_file}")


def test_commit_on_top_of_bump_branch_pushes(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    first_sha = h.remote_sha()

    # Add a commit on top of the bump branch on origin.
    git(h.repo, "checkout", "-q", h.branch)
    commit(h.repo, "fix: follow-up on bump branch", {"extra.txt": "hand edit\n"})
    extra_sha = h.remote_sha()
    assert extra_sha != first_sha
    git(h.repo, "checkout", "-q", "main")

    h.spy.reset()
    assert h.run() == 0
    assert h.spy.pushes == 1
    assert h.remote_sha() != extra_sha


def test_extra_commit_before_bump_commit_on_branch_pushes(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    # Manually create the bump branch with an extra commit first, then the bump on top.
    git(h.repo, "checkout", "-q", "-B", h.branch)
    commit(h.repo, "fix: extra before bump", {"extra.txt": "hand edit\n"})
    commit(h.repo, "chore: manual bump", {"deploy/pins.txt": "# header\nlib==1.1.0\n"})
    tip_sha = h.remote_sha()
    git(h.repo, "checkout", "-q", "main")

    assert h.run() == 0
    assert h.spy.pushes == 1
    assert h.remote_sha() != tip_sha


def test_pr_not_opened_on_first_run_is_opened_on_second_without_pushing(tmp_path, monkeypatch):
    for mode in ("plain", "engine"):
        sub = tmp_path / mode
        sub.mkdir()
        h = Harness(sub, monkeypatch, mode)
        real_create = h.client.create_pull_request

        def fail_once(*args, **kwargs):
            raise GitHubError("transient 502")

        h.client.create_pull_request = fail_once
        assert h.run() == 1
        assert h.spy.pushes == 1
        first_sha = h.remote_sha()
        assert first_sha
        assert h.client.pulls == []

        # Second run: remote already has the commit, so no push — but the PR is opened.
        h.client.create_pull_request = real_create
        h.spy.reset()
        assert h.run() == 0
        assert h.spy.pushes == 0
        assert h.remote_sha() == first_sha
        assert len(h.client.pulls) == 1


def test_depth_1_checkout(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    first_sha = h.remote_sha()

    # 1. Base unchanged, fresh depth-1 checkout -> no push.
    shallow1 = h.shallow_clone("shallow1")
    h.spy.reset()
    assert h.run(repo_dir=shallow1) == 0
    assert h.spy.pushes == 0
    assert h.remote_sha() == first_sha

    # 2. Base moved in another file, fresh depth-1 checkout -> no push.
    commit(h.repo, "chore: move base elsewhere", {"deploy/other.txt": "moved\n"})
    shallow2 = h.shallow_clone("shallow2")
    h.spy.reset()
    assert h.run(repo_dir=shallow2) == 0
    assert h.spy.pushes == 0
    assert h.remote_sha() == first_sha

    # 3. Base moved in the same file, fresh depth-1 checkout -> pushes.
    commit(h.repo, "chore: move base in pin file", {"deploy/pins.txt": "# v2\nlib==1.0.0\n"})
    shallow3 = h.shallow_clone("shallow3")
    h.spy.reset()
    assert h.run(repo_dir=shallow3) == 0
    assert h.spy.pushes == 1
    second_sha = h.remote_sha()
    assert second_sha != first_sha

    # 4. Newer version, fresh depth-1 checkout -> pushes.
    h.set_upstream("v1.2.0")
    shallow4 = h.shallow_clone("shallow4")
    h.spy.reset()
    assert h.run(repo_dir=shallow4) == 0
    assert h.spy.pushes == 1
    assert h.remote_sha() != second_sha


def test_different_commit_message_same_change_does_not_push(tmp_path, monkeypatch):
    repo = make_release_repo(tmp_path, monkeypatch, BASE_FILES)
    spy = SpyCommit()
    branch = f"{PREFIX}lib"

    (repo / "deploy/pins.txt").write_text("# header\nlib==1.1.0\n", encoding="utf-8")
    assert spy(str(repo), branch, ["deploy/pins.txt"], "chore(lib): bump 1.0.0 -> 1.1.0") is True
    assert spy.pushes == 1
    first_sha = git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]

    # Different message (e.g. switching commit format), identical file change -> no push.
    spy.reset()
    (repo / "deploy/pins.txt").write_text("# header\nlib==1.1.0\n", encoding="utf-8")
    assert spy(str(repo), branch, ["deploy/pins.txt"], "chore: bump lib to 1.1.0") is True
    assert spy.pushes == 0
    assert git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0] == first_sha


def test_deleted_remote_branch_with_stale_tracking_ref_still_pushes(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    assert h.remote_sha()

    # Delete the branch on origin without pruning the local tracking ref.
    git(tmp_path / "origin.git", "branch", "-D", h.branch)
    assert h.remote_sha() == ""

    h.spy.reset()
    assert h.run() == 0
    assert h.spy.pushes == 1
    assert h.remote_sha() != ""


def test_merged_and_reverted_branch_still_pushes(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, "plain")
    assert h.run() == 0
    first_sha = h.remote_sha()

    # Merge the bump branch into main (keeping the branch on origin), then revert it.
    git(h.repo, "merge", "--no-ff", "-q", "-m", "merge bump", h.branch)
    git(h.repo, "push", "-q", "origin", "main")
    commit(h.repo, "revert bump", {"deploy/pins.txt": "# header\nlib==1.0.0\n"})

    h.spy.reset()
    assert h.run() == 0
    assert h.spy.pushes == 1
    assert h.remote_sha() != first_sha


# ── optional capture group that does not participate in a match ──────────────


def test_optional_empty_group_does_not_crash_engine_and_other_targets_run():
    client = FakeGitHubClient()
    client.releases = {"owner/bad": "v2.0.0", "owner/good": "v1.1.0"}
    files = {"bad.txt": "lib\n", "good.txt": "good==1.0.0\n"}
    targets = {
        "bad": {
            "name": "bad",
            "repo": "owner/bad",
            "file": "bad.txt",
            "pattern": r"lib(?:==(\S+))?",
        },
        "good": {
            "name": "good",
            "repo": "owner/good",
            "file": "good.txt",
            "pattern": r"good==([0-9.]+)",
        },
    }
    written: dict[str, str] = {}
    engine = ReleaseWatchEngine(
        targets,
        client,
        mode=MODE_PUSH,
        reader=lambda p: files[pathlib.Path(p).name],
        writer=lambda p, text: written.__setitem__(pathlib.Path(p).name, text),
        commit_fn=lambda *a, **kw: True,
        changed_files=lambda _: set(),
    )
    units = [unit_for_target(targets["bad"]), unit_for_target(targets["good"])]
    rc, report = run_units(units, engine)
    assert rc == 1
    by_unit = {u["name"]: u for u in report["units"]}
    assert by_unit["bad"]["status"] == "error"
    assert by_unit["good"]["status"] == "changed"
    assert written == {"good.txt": "good==1.1.0\n"}
    assert [pr.head for pr in client.pulls] == [f"{PREFIX}good"]


def test_optional_empty_group_in_group_does_not_stop_next_group():
    client = FakeGitHubClient()
    client.releases = {"owner/bad": "v2.0.0", "owner/good": "v1.1.0"}
    files = {"bad.txt": "lib\n", "good.txt": "good==1.0.0\n"}
    targets = {
        "bad": {
            "name": "bad",
            "repo": "owner/bad",
            "file": "bad.txt",
            "pattern": r"lib(?:==(\S+))?",
        },
        "good": {
            "name": "good",
            "repo": "owner/good",
            "file": "good.txt",
            "pattern": r"good==([0-9.]+)",
        },
    }
    written: dict[str, str] = {}
    engine = ReleaseWatchEngine(
        targets,
        client,
        mode=MODE_PUSH,
        reader=lambda p: files[pathlib.Path(p).name],
        writer=lambda p, text: written.__setitem__(pathlib.Path(p).name, text),
        commit_fn=lambda *a, **kw: True,
        changed_files=lambda _: set(),
    )
    units = [
        unit_for_group({"name": "g1", "targets": ["bad"]}),
        unit_for_group({"name": "g2", "targets": ["good"]}),
    ]
    rc, report = run_units(units, engine)
    assert rc == 1
    by_unit = {u["name"]: u for u in report["units"]}
    assert by_unit["g1"]["status"] == "error"
    assert by_unit["g2"]["status"] == "changed"
    assert written == {"good.txt": "good==1.1.0\n"}


def test_optional_empty_group_in_plain_flow_reports_and_continues(capsys):
    client = FakeGitHubClient()
    client.releases = {"owner/bad": "v2.0.0", "owner/good": "v1.1.0"}
    files = {"bad.txt": "lib\n", "good.txt": "good==1.0.0\n"}
    written: dict[str, str] = {}
    rc = release_watch(
        [
            {
                "name": "bad",
                "repo": "owner/bad",
                "file": "bad.txt",
                "pattern": r"lib(?:==(\S+))?",
            },
            {
                "name": "good",
                "repo": "owner/good",
                "file": "good.txt",
                "pattern": r"good==([0-9.]+)",
            },
        ],
        client,
        reader=lambda p: files[pathlib.Path(p).name],
        writer=lambda p, text: written.__setitem__(pathlib.Path(p).name, text),
        commit_fn=lambda *a, **kw: True,
        restore_fn=functools.partial(lambda *a: None),
    )
    assert rc == 1
    assert "[bad] error:" in capsys.readouterr().out
    assert written == {"good.txt": "good==1.1.0\n"}
    assert [pr.head for pr in client.pulls] == [f"{PREFIX}good"]
