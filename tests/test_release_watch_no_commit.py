"""release-watch --no-commit then --publish: units stay apart, in a real checkout and origin."""

from __future__ import annotations

import json
import subprocess

import pytest

from deputy import cli
from deputy.flows import release_watch
from deputy.github import GitHubError
from deputy.gitutils import commit_to_branch
from deputy.release_watch_plan import ReleaseWatchEngine, run_units, unit_for_target
from fakes import FakeGitHubClient

SHARED = "lib-a==1.0.0\n# one\n# two\n# three\nlib-b==1.0.0\n"


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class Checkout:
    """A clone with a bare origin, a config beside it, and the CLI run against both."""

    def __init__(self, tmp_path, capsys) -> None:
        self.tmp, self.capsys = tmp_path, capsys
        self.work, self.origin = tmp_path / "work", tmp_path / "origin.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
        _git(tmp_path, "init", "-q", "-b", "main", "work")
        _git(self.work, "config", "user.name", "Some Dev")
        _git(self.work, "config", "user.email", "dev@example.com")
        self.write("shared.txt", SHARED)
        self.write("a.txt", "lib-a==1.0.0\n")
        self.write("b.txt", "lib-b==1.0.0\n")
        self.write("all.lock", "locked\n")
        self.write("notes.txt", "notes\n")
        _git(self.work, "add", ".")
        _git(self.work, "commit", "-qm", "chore: start")
        _git(self.work, "remote", "add", "origin", str(self.origin))
        _git(self.work, "push", "-q", "-u", "origin", "main")
        self.client = FakeGitHubClient()
        self.client.origin = str(self.origin)
        self.client.releases = {"owner/lib-a": "v1.1.0", "owner/lib-b": "v1.1.0"}

    def write(self, name, text):
        (self.work / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.work / name).read_text(encoding="utf-8")

    def status(self):
        return _git(self.work, "status", "--porcelain").splitlines()

    def _cli(self, *argv):
        self.capsys.readouterr()
        rc = cli.main(["release-watch", *argv, "--repo-dir", str(self.work)])
        return rc, self.capsys.readouterr().out

    def plan(self, a, b=None, extra=""):
        """``--all --no-commit --json``; ``a``/``b`` map a target's keys to TOML values."""
        config = self.tmp / "deputy.toml"
        tables = []
        for name, keys in (("lib-a", a), ("lib-b", b)):
            if keys is None:
                continue
            tables.append(
                f'[[release_watch]]\nname = "{name}"\nrepo = "owner/{name}"\n'
                f"pattern = '{name}==([0-9.]+)'\n"
                + "".join(f"{k} = {json.dumps(v)}\n" for k, v in keys.items())
            )
        config.write_text("\n".join([*tables, extra]), encoding="utf-8")
        rc, out = self._cli("--all", "--no-commit", "--json", "--config", str(config))
        self.report = json.loads(out)
        return rc, self.report["units"]

    def publish(self):
        path = self.tmp / "plan.json"
        path.write_text(json.dumps(self.report), encoding="utf-8")
        # Not --json: git writes to the same stdout, and the PRs and branches tell.
        rc, _ = self._cli("--publish", str(path))
        return rc

    def pushed(self) -> dict[str, dict[str, str]]:
        """Each bump branch on the origin -> the files it changes, with their content."""
        out = {}
        for ref in _git(self.origin, "for-each-ref", "--format=%(refname:short)").splitlines():
            if ref != "main":
                files = _git(self.origin, "diff", "--name-only", f"main...{ref}").split()
                out[ref.rsplit("/", 1)[1]] = {
                    f: _git(self.origin, "show", f"{ref}:{f}") for f in files
                }
        return out

    def prs(self):
        return [pr.head.rsplit("/", 1)[1] for pr in self.client.pulls]


@pytest.fixture
def co(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.delenv("DEPUTY_UPSTREAM_API_URL", raising=False)
    monkeypatch.setenv("GH_TOKEN", "x")
    checkout = Checkout(tmp_path, capsys)
    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: checkout.client)
    return checkout


def _statuses(units):
    return [u["status"] for u in units]


# ── units that share a file ───────────────────────────────────────────────────


def test_a_failed_units_pin_does_not_reach_the_next_units_branch(co):
    rc, units = co.plan({"file": "shared.txt", "run": ["exit 3"]}, {"file": "shared.txt"})
    assert rc == 1 and _statuses(units) == ["error", "changed"]
    assert co.read("shared.txt") == SHARED.replace("lib-b==1.0.0", "lib-b==1.1.0")
    assert co.publish() == 1  # the failed unit is still reported
    bumped = SHARED.replace("lib-b==1.0.0", "lib-b==1.1.0").strip()
    assert co.pushed() == {"lib-b": {"shared.txt": bumped}}
    assert co.prs() == ["lib-b"]


def test_a_second_unit_with_pins_in_the_same_file_is_refused_before_it_runs(co):
    rc, units = co.plan({"file": "shared.txt"}, {"file": "shared.txt", "run": ["touch ran.txt"]})
    assert rc == 1 and _statuses(units) == ["changed", "error"]
    error = units[1]["error"]
    assert "shared.txt" in error and "target 'lib-a'" in error
    assert "one group" in error and "--group / --target" in error
    assert units[1]["commands"] == [] and not (co.work / "ran.txt").exists()
    bumped = SHARED.replace("lib-a==1.0.0", "lib-a==1.1.0")
    assert co.read("shared.txt") == bumped
    assert co.publish() == 1
    assert co.pushed() == {"lib-a": {"shared.txt": bumped.strip()}}
    assert co.prs() == ["lib-a"]


def test_a_differently_spelled_path_is_the_same_file(co):
    _, units = co.plan({"file": "shared.txt"}, {"file": "./shared.txt"})
    assert _statuses(units) == ["changed", "error"]
    assert "already changed by target 'lib-a'" in units[1]["error"]


def test_a_lock_file_both_units_change_is_refused_after_the_commands(co):
    _, units = co.plan(
        {"file": "a.txt", "run": ["echo a >> all.lock"]},
        {"file": "b.txt", "run": ["echo b >> all.lock", "touch new.txt"]},
    )
    assert _statuses(units) == ["changed", "error"]
    assert "all.lock was already changed by target 'lib-a'" in units[1]["error"]
    # The first unit's change stays as it left it; nothing of the second does.
    assert co.read("all.lock") == "locked\na\n"
    assert co.status() == ["M a.txt", " M all.lock"]
    co.publish()
    assert co.pushed() == {"lib-a": {"a.txt": "lib-a==1.1.0", "all.lock": "locked\na"}}
    assert co.prs() == ["lib-a"]


def test_a_shared_file_the_second_unit_rewrites_with_the_same_content_is_no_conflict(co):
    relock = "echo relocked > all.lock"
    rc, units = co.plan({"file": "a.txt", "run": [relock]}, {"file": "b.txt", "run": [relock]})
    assert rc == 0
    assert [u["files"] for u in units] == [["a.txt", "all.lock"], ["b.txt"]]


def test_a_command_that_reverts_an_earlier_units_file_is_refused(co):
    _, units = co.plan({"file": "a.txt"}, {"file": "b.txt", "run": ["git checkout -q -- a.txt"]})
    assert _statuses(units) == ["changed", "error"]
    assert "a.txt was already changed" in units[1]["error"]
    assert co.read("a.txt") == "lib-a==1.1.0\n" and co.read("b.txt") == "lib-b==1.0.0\n"


def test_one_target_in_two_groups_is_refused_the_second_time(co):
    groups = "".join(
        f'[[release_watch_group]]\nname = "{g}"\ntargets = ["lib-a"]\n' for g in ("one", "two")
    )
    _, units = co.plan({"file": "a.txt"}, extra=groups)
    assert _statuses(units) == ["changed", "error"]
    assert "a.txt was already changed by group 'one'" in units[1]["error"]


@pytest.mark.parametrize("still", ["lib-a", "lib-b"])
def test_sharing_a_file_is_fine_when_only_one_unit_moves(co, still):
    co.client.releases[f"owner/{still}"] = "v1.0.0"
    rc, units = co.plan({"file": "shared.txt"}, {"file": "shared.txt"})
    assert rc == 0 and sorted(_statuses(units)) == ["changed", "unchanged"]
    assert co.publish() == 0
    (moved,) = {"lib-a", "lib-b"} - {still}
    assert co.prs() == [moved] and list(co.pushed()) == [moved]


def test_a_file_whose_pin_is_already_new_is_left_to_the_unit_that_changes_it(co):
    # lib-a moves in a.txt only: its pin in shared.txt is not older than the release.
    text = SHARED.replace("lib-a==1.0.0", "lib-a==1.1.0")
    co.write("shared.txt", text)
    _git(co.work, "commit", "-qam", "chore: bump one")
    _git(co.work, "push", "-q")
    rc, units = co.plan({"files": ["a.txt", "shared.txt"]}, {"file": "shared.txt"})
    assert rc == 0 and [u["files"] for u in units] == [["a.txt"], ["shared.txt"]]
    assert co.publish() == 0
    assert {b: list(f) for b, f in co.pushed().items()} == {
        "lib-a": ["a.txt"],
        "lib-b": ["shared.txt"],
    }


def test_units_without_a_shared_file_are_both_published(co):
    rc, units = co.plan(
        {"file": "a.txt", "run": ["echo a > a.lock"]}, {"file": "b.txt", "run": ["echo b > b.lock"]}
    )
    assert rc == 0 and _statuses(units) == ["changed", "changed"]
    assert co.publish() == 0
    assert co.pushed() == {
        "lib-a": {"a.lock": "a", "a.txt": "lib-a==1.1.0"},
        "lib-b": {"b.lock": "b", "b.txt": "lib-b==1.1.0"},
    }
    assert co.prs() == ["lib-a", "lib-b"]
    assert co.status() == []


def test_what_a_command_staged_goes_to_its_own_units_branch(co):
    _, units = co.plan({"file": "a.txt"}, {"file": "b.txt", "run": ["git mv notes.txt moved.txt"]})
    assert units[1]["files"] == ["b.txt", "moved.txt", "notes.txt"]
    assert co.publish() == 0
    assert list(co.pushed()["lib-a"]) == ["a.txt"]
    assert "moved.txt" in _git(co.origin, "ls-tree", "--name-only", "-r", co.client.pulls[1].head)


def test_file_changed_before_and_again_by_run_is_included_in_single_unit_no_commit(co):
    co.write("all.lock", "dirty\n")
    co.write("notes.txt", "edited\n")
    rc, units = co.plan({"file": "a.txt", "run": ["echo relocked >> all.lock"]})
    assert rc == 0
    assert units[0]["files"] == ["a.txt", "all.lock"]
    assert co.publish() == 0
    assert co.pushed() == {
        "lib-a": {"a.txt": "lib-a==1.1.0", "all.lock": "dirty\nrelocked"},
    }
    assert co.read("notes.txt") == "edited\n"


def test_file_changed_before_and_again_by_run_is_included_in_multi_unit_no_commit(co):
    co.write("all.lock", "dirty\n")
    co.write("notes.txt", "edited\n")
    rc, units = co.plan(
        {"file": "a.txt", "run": ["echo relocked >> all.lock"]},
        {"file": "b.txt"},
    )
    assert rc == 0
    assert [u["files"] for u in units] == [["a.txt", "all.lock"], ["b.txt"]]
    assert co.publish() == 0
    assert co.pushed() == {
        "lib-a": {"a.txt": "lib-a==1.1.0", "all.lock": "dirty\nrelocked"},
        "lib-b": {"b.txt": "lib-b==1.1.0"},
    }
    assert co.read("notes.txt") == "edited\n"


def test_file_changed_before_and_again_by_run_in_push_mode_and_restored_on_failure(co):
    co.write("all.lock", "dirty\n")
    co.write("notes.txt", "edited\n")

    failing_target = {**TARGET, "run": ["echo broken >> all.lock; exit 2"]}
    fail_engine = ReleaseWatchEngine(
        {"lib-a": failing_target}, co.client, repo_dir=str(co.work), log=lambda _: None
    )
    rc, fail_report = run_units([unit_for_target(failing_target)], fail_engine)
    assert rc == 1 and fail_report["units"][0]["status"] == "error"
    assert co.read("all.lock") == "dirty\n"
    assert co.read("notes.txt") == "edited\n"
    assert co.pushed() == {}

    ok_target = {**TARGET, "run": ["echo relocked >> all.lock"]}
    ok_engine = ReleaseWatchEngine(
        {"lib-a": ok_target}, co.client, repo_dir=str(co.work), log=lambda _: None
    )
    rc, ok_report = run_units([unit_for_target(ok_target)], ok_engine)
    assert rc == 0
    assert ok_report["units"][0]["files"] == ["a.txt", "all.lock"]
    assert co.pushed() == {
        "lib-a": {"a.txt": "lib-a==1.1.0", "all.lock": "dirty\nrelocked"},
    }
    assert co.read("notes.txt") == "edited\n"


# ── a failed unit leaves the checkout as it was ───────────────────────────────


def test_uncommitted_work_survives_a_failed_unit(co):
    co.write("notes.txt", "edited\n")
    co.write("a.txt", "lib-a==1.0.0\n# edited\n")
    co.write("all.lock", "staged\n")
    _git(co.work, "add", "all.lock")
    co.write("all.lock", "staged\nedited\n")
    co.write("mine.txt", "untracked\n")
    co.write("other.txt", "untracked too\n")
    (co.work / "mine.txt").chmod(0o755)
    before = co.status()
    spoil = "echo x | tee -a notes.txt all.lock other.txt made.txt; rm mine.txt; git add -A; exit 1"
    _, units = co.plan({"file": "a.txt", "run": [spoil]}, {"file": "b.txt"})
    assert _statuses(units) == ["error", "changed"]
    assert "not put back" not in units[0]["error"]
    assert co.read("notes.txt") == "edited\n"
    assert co.read("a.txt") == "lib-a==1.0.0\n# edited\n"
    assert co.read("all.lock") == "staged\nedited\n"
    assert _git(co.work, "show", ":all.lock") == "staged"
    assert co.read("mine.txt") == "untracked\n"
    assert (co.work / "mine.txt").stat().st_mode & 0o777 == 0o755
    assert co.read("other.txt") == "untracked too\n"
    assert sorted(co.status()) == sorted([*before, " M b.txt"])


def test_a_failed_units_new_and_deleted_files_are_undone(co):
    spoil = "mkdir d; touch d/new.txt a.lock; rm notes.txt; git mv all.lock z.lock; exit 1"
    co.plan({"file": "a.txt", "run": [spoil]}, {"file": "b.txt"})
    assert co.status() == ["M b.txt"]


def test_an_ignored_file_survives_a_failed_unit_that_rewrote_the_ignore_file(co):
    co.write(".gitignore", "*.local\n")
    _git(co.work, "add", ".gitignore")
    _git(co.work, "commit", "-qm", "chore: ignore")
    co.write("my.local", "mine\n")
    co.plan({"file": "a.txt", "run": ["echo > .gitignore; exit 1"]}, {"file": "b.txt"})
    assert co.read("my.local") == "mine\n"
    assert co.status() == ["M b.txt"]


def test_what_cannot_be_put_back_is_named(co):
    spoil = "git init -q nested; touch nested/f; exit 1"
    _, units = co.plan({"file": "a.txt", "run": [spoil]}, {"file": "b.txt"})
    assert _statuses(units) == ["error", "changed"]
    assert "not put back: nested/" in units[0]["error"]
    assert units[1]["files"] == ["b.txt"]


def test_a_single_failing_unit_is_left_for_looking_at(co):
    rc, units = co.plan({"file": "a.txt", "run": ["touch new.txt; exit 1"]})
    assert rc == 1 and _statuses(units) == ["error"]
    assert co.read("a.txt") == "lib-a==1.1.0\n"
    assert (co.work / "new.txt").exists()


# ── nothing to commit, or a commit that fails ─────────────────────────────────


def test_publishing_files_that_hold_no_change_is_an_error(co):
    co.plan({"file": "a.txt"}, {"file": "b.txt"})
    _git(co.work, "checkout", "-q", "--", "a.txt")
    assert co.publish() == 1
    assert co.prs() == ["lib-b"] and list(co.pushed()) == ["lib-b"]


def test_a_commit_that_fails_in_publish_stays_out_of_the_next_units_branch(co):
    co.plan({"file": "a.txt"}, {"file": "b.txt"})
    hook = co.work / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n! grep -q 1.1.0 a.txt || [ -e .git/once ] || ! touch .git/once\n")
    hook.chmod(0o755)
    assert co.publish() == 1
    assert co.pushed() == {"lib-b": {"b.txt": "lib-b==1.1.0"}}
    assert co.read("a.txt") == "lib-a==1.1.0\n"  # still there to publish again


def _committed_pin_edited_back(co):
    """The commit holds the new version already; only the working copy is older."""
    co.write("a.txt", "lib-a==1.1.0\n")
    _git(co.work, "commit", "-qam", "chore: bump")
    co.write("a.txt", "lib-a==1.0.0\n")


TARGET = {
    "name": "lib-a",
    "repo": "owner/lib-a",
    "file": "a.txt",
    "pattern": r"lib-a==([0-9.]+)",
}


def test_push_mode_with_nothing_to_commit_asks_for_no_pr(co):
    _committed_pin_edited_back(co)
    engine = ReleaseWatchEngine({"lib-a": TARGET}, co.client, repo_dir=str(co.work))
    rc, report = run_units([unit_for_target(TARGET)], engine)
    (unit,) = report["units"]
    assert rc == 0 and unit["status"] == "unchanged"
    assert unit["pr"] is None and unit["title"] == "" and unit["files"] == []
    assert co.prs() == [] and co.pushed() == {}


def test_the_plain_flow_with_nothing_to_commit_asks_for_no_pr(co):
    _committed_pin_edited_back(co)
    assert release_watch([TARGET], co.client, repo_dir=str(co.work)) == 0
    assert "[lib-a] nothing to commit" in co.capsys.readouterr().out
    assert co.prs() == [] and co.pushed() == {}


def test_the_plain_image_flow_with_nothing_to_commit_asks_for_no_pr(co):
    deploy = (
        "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n"
        "        - name: app\n          image: registry.example/app:{}\n"
    )
    co.write("deploy.yaml", deploy.format("v1.1.0"))
    _git(co.work, "add", ".")
    _git(co.work, "commit", "-qm", "chore: deploy")
    co.write("deploy.yaml", deploy.format("v1.0.0"))
    target = {
        "name": "lib-a",
        "repo": "owner/lib-a",
        "file": "deploy.yaml",
        "image": "registry.example/app",
        "containers": ["app"],
        "tag_template": "v{version}",
    }
    assert release_watch([target], co.client, repo_dir=str(co.work)) == 0
    assert "[lib-a] nothing to commit" in co.capsys.readouterr().out
    assert co.prs() == [] and co.pushed() == {}


def test_commit_to_branch_tells_whether_it_committed(co):
    assert commit_to_branch(str(co.work), "bump/a", ["a.txt"], "chore: a") is False
    co.write("a.txt", "lib-a==1.1.0\n")
    assert commit_to_branch(str(co.work), "bump/a", ["a.txt"], "chore: a") is True


def test_the_fake_refuses_a_pr_from_a_branch_the_origin_lacks(co):
    with pytest.raises(GitHubError) as err:
        co.client.create_pull_request(head="bump/none", base="main", title="t", body="")
    assert err.value.status == 422
