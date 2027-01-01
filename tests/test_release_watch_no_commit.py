"""release-watch --no-commit then --publish: units stay apart, in a real checkout and origin."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from deputy import cli
from deputy.flows import release_watch
from deputy.github import GitHubError
from deputy.gitutils import commit_to_branch
from deputy.release_watch_plan import (
    ReleaseWatchEngine,
    publish_report,
    run_units,
    unit_for_target,
)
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


# ── files that were changed before the run, in both modes ─────────────────────

MODES = pytest.mark.parametrize("mode", ["push", "no-commit"])
UNITS = pytest.mark.parametrize("several", [False, True], ids=["one-unit", "two-units"])


def _engine_run(co, mode, *runs):
    """One unit for lib-a, lib-b with these commands; returns (units, log lines)."""
    targets = [
        {
            "name": name,
            "repo": f"owner/{name}",
            "file": f"{name[-1]}.txt",
            "pattern": f"{name}==([0-9.]+)",
            "run": run,
        }
        for name, run in zip(("lib-a", "lib-b"), runs, strict=False)
    ]
    log = []
    engine = ReleaseWatchEngine(
        {t["name"]: t for t in targets},
        co.client,
        repo_dir=str(co.work),
        mode=mode,
        log=log.append,
    )
    _, co.report = run_units([unit_for_target(t) for t in targets], engine)
    return co.report["units"], log


def _publish_if_needed(co, mode):
    if mode == "no-commit":
        assert co.publish() == 0


@MODES
@UNITS
def test_an_untracked_file_that_changes_during_the_run_stays_out(co, mode, several):
    name = "rün log.txt"
    co.write(name, "before\n")
    co.write("mine.txt", "mine\n")
    runs = [[f"echo {x} >> '{name}'; echo {x} > {x}.lock; git add -A"] for x in "ab"]
    units, log = _engine_run(co, mode, *runs[: 1 + several])
    assert [u["files"] for u in units] == [["a.txt", "a.lock"], ["b.txt", "b.lock"]][: 1 + several]
    named = [line for line in log if name in line and "] $ " not in line]
    assert len(named) == len(units) and all("untracked before the run" in x for x in named)
    _publish_if_needed(co, mode)
    for x, files in zip("ab", co.pushed().values(), strict=False):
        assert files == {f"{x}.lock": x, f"{x}.txt": f"lib-{x}==1.1.0"}
    assert len(co.pushed()) == len(units)
    assert co.read(name) == "before\na\n" + "b\n" * several
    assert co.read("mine.txt") == "mine\n"
    _git(co.work, "config", "core.quotePath", "false")
    assert co.status() == ["?? mine.txt", f'?? "{name}"']


@MODES
@UNITS
def test_earlier_edits_that_get_committed_are_named(co, mode, several):
    co.write("a.txt", "lib-a==1.0.0\n# edited\n")
    co.write("all.lock", "edited\n")
    co.write("notes.txt", "edited\n")
    units, log = _engine_run(co, mode, *[["echo more >> all.lock"], []][: 1 + several])
    assert units[0]["files"] == ["a.txt", "all.lock"]
    (line,) = [line for line in log if "uncommitted changes" in line]
    assert line.startswith("[lib-a]") and line.endswith(": a.txt, all.lock")
    _publish_if_needed(co, mode)
    body = co.client.pulls[0].body
    assert body == units[0]["body"]
    assert "Had uncommitted changes before the run" in body
    assert "- `a.txt`\n- `all.lock`\n" in body and "notes.txt" not in body
    assert co.pushed()["lib-a"] == {
        "a.txt": "lib-a==1.1.0\n# edited",
        "all.lock": "edited\nmore",
    }
    assert co.read("notes.txt") == "edited\n"
    assert all("uncommitted" not in pr.body for pr in co.client.pulls[1:])


def _run_and_publish(co, mode, *runs):
    """Like `_engine_run`, with the --publish half for no-commit; (units, log) of the last."""
    units, log = _engine_run(co, mode, *runs)
    if mode == "push":
        return units, log
    assert not any("notes" in line for line in log)
    log = []
    _, out = publish_report(co.report, co.client, repo_dir=str(co.work), log=log.append)
    return out["units"], log


def _named(log):
    return [line for line in log if "had uncommitted changes" in line]


@MODES
@UNITS
@pytest.mark.parametrize("pin_edited", [False, True], ids=["clean-pin", "edited-pin"])
def test_a_staged_edit_is_named_on_the_unit_whose_commit_takes_it(co, mode, several, pin_edited):
    if pin_edited:
        co.write("a.txt", "lib-a==1.0.0\n# edited\n")
    co.write("all.lock", "unstaged\n")
    co.write("notes.txt", "staged\n")
    co.write("nöw file.txt", "new\n")
    _git(co.work, "add", "notes.txt", "nöw file.txt")
    units, log = _run_and_publish(co, mode, *[["true"], ["true"]][: 1 + several])
    assert _statuses(units) == ["changed"] * len(units)
    assert units[0]["files"] == ["a.txt", "notes.txt", "nöw file.txt"]
    first, *rest = co.client.pulls
    assert first.body == units[0]["body"]
    assert first.body.count("Had uncommitted changes before the run") == 1
    assert first.body.count("- `notes.txt`\n") == first.body.count("- `nöw file.txt`\n") == 1
    assert ("- `a.txt`\n" in first.body) is pin_edited
    assert "all.lock" not in first.body
    (line,) = [line for line in _named(log) if "notes.txt" in line]
    assert line.startswith("[lib-a]") and line.endswith(": notes.txt, nöw file.txt")
    assert _git(co.origin, "show", f"{first.head}:notes.txt") == "staged"
    # The next commit does not get it, and says nothing.
    assert all("uncommitted" not in pr.body for pr in rest)
    assert [u["files"] for u in units[1:]] == [["b.txt"]] * several
    assert co.read("all.lock") == "unstaged\n"


@MODES
def test_a_file_edited_again_after_staging_is_committed_as_staged(co, mode):
    co.write("notes.txt", "staged\n")
    _git(co.work, "add", "notes.txt")
    co.write("notes.txt", "staged\nedited\n")
    units, log = _run_and_publish(co, mode, ["true"])
    # The edit on top keeps git from leaving the bump branch, which is pushed by then.
    assert _statuses(units) == ["error"] and co.prs() == []
    assert co.pushed() == {"lib-a": {"a.txt": "lib-a==1.1.0", "notes.txt": "staged"}}
    assert units[0]["files"] == ["a.txt", "notes.txt"]
    assert len(_named(log)) == 1 and "notes.txt" in _named(log)[0]
    assert co.read("notes.txt") == "staged\nedited\n"


@MODES
def test_a_staged_edit_is_not_named_when_the_commit_fails(co, mode):
    co.write("notes.txt", "staged\n")
    _git(co.work, "add", "notes.txt")
    _hook(co, "commit-msg", '! grep -q lib-a "$1"')
    units, log = _run_and_publish(co, mode, ["true"], ["true"])
    assert _statuses(units) == ["error", "changed"]
    assert units[0]["files"] == ["a.txt"] and "uncommitted" not in units[0]["body"]
    (line,) = _named(log)
    assert line.startswith("[lib-b]") and "- `notes.txt`" in co.client.pulls[0].body


@MODES
def test_an_edit_the_command_takes_back_is_not_named(co, mode):
    co.write("notes.txt", "staged\n")
    _git(co.work, "add", "notes.txt")
    _, log = _engine_run(co, mode, ["echo notes > notes.txt"])
    _publish_if_needed(co, mode)
    assert co.pushed() == {"lib-a": {"a.txt": "lib-a==1.1.0"}}
    assert _named(log) == [] and "uncommitted" not in co.client.pulls[0].body


def test_an_untracked_pin_file_is_committed_without_a_note(co):
    _git(co.work, "rm", "-q", "--cached", "a.txt")
    _git(co.work, "commit", "-qm", "chore: untrack")
    units, log = _engine_run(co, "push", ["true"])
    assert units[0]["files"] == ["a.txt"] and list(co.pushed()["lib-a"]) == ["a.txt"]
    assert "uncommitted" not in units[0]["body"] and not any("untracked" in x for x in log)


def test_an_untracked_file_an_earlier_unit_made_is_still_a_shared_one(co):
    units, _ = _engine_run(co, "no-commit", ["echo a > new.lock"], ["echo b >> new.lock"])
    assert _statuses(units) == ["changed", "error"]
    assert "new.lock was already changed by target 'lib-a'" in units[1]["error"]
    assert co.read("new.lock") == "a\n"


@MODES
def test_an_ignored_file_the_command_adds_is_committed(co, mode):
    co.write(".git/info/exclude", "*.gen\n")
    co.write("mine.gen", "mine\n")
    units, _ = _engine_run(co, mode, ["echo x > out.gen; git add -f out.gen"])
    assert units[0]["files"] == ["a.txt", "out.gen"]
    _publish_if_needed(co, mode)
    assert co.pushed() == {"lib-a": {"a.txt": "lib-a==1.1.0", "out.gen": "x"}}


@MODES
@UNITS
def test_a_bump_in_the_second_of_the_checkout_is_not_lost(co, mode, several, monkeypatch):
    # Same size and same time as the file git has in its index, which is as old.
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")  # `git status` would renew the index
    then = 1_700_000_000
    _git(co.work, "config", "core.trustctime", "false")
    for path in (p for p in co.work.iterdir() if p.is_file()):
        os.utime(path, (then, then))
    _git(co.work, "update-index", "-q", "--really-refresh")
    os.utime(co.work / ".git" / "index", (then, then))
    runs = [[f"touch -d @{then} {x}.txt; echo {x} > {x}.lock; git add -A"] for x in "ab"]
    _engine_run(co, mode, *runs[: 1 + several])
    _publish_if_needed(co, mode)
    assert co.pushed()["lib-a"] == {"a.lock": "a", "a.txt": "lib-a==1.1.0"}


REMAKE = (
    "rm tool.sh link.txt; echo x > tool.sh; echo x > link.txt; echo x > all.lock; "
    "chmod 444 tool.sh; git mv notes.txt moved.txt; git add -A"
)


def _hook(co, name, script):
    path = co.work / ".git" / "hooks" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)


@UNITS
@pytest.mark.parametrize("fails", ["command", "commit", "push"])
def test_a_failed_unit_in_push_mode_puts_mode_links_and_deletions_back(co, fails, several):
    co.write("tool.sh", "tool\n")
    (co.work / "tool.sh").chmod(0o755)
    (co.work / "link.txt").symlink_to("notes.txt")
    (co.work / "all.lock").unlink()
    before = co.status()
    if fails == "commit":
        _hook(co, "commit-msg", '! grep -q lib-a "$1"')
    elif fails == "push":
        _hook(co, "pre-push", "! git log -1 --format=%s | grep -q lib-a")
    runs = [[REMAKE + ("; exit 1" if fails == "command" else "")], ["true"]]
    units, _ = _engine_run(co, "push", *runs[: 1 + several])
    assert _statuses(units) == ["error", "changed"][: 1 + several]
    assert "not put back" not in units[0]["error"]
    assert co.read("tool.sh") == "tool\n"
    assert (co.work / "tool.sh").stat().st_mode & 0o777 == 0o755
    assert (co.work / "link.txt").is_symlink() and co.read("link.txt") == "notes\n"
    assert co.status() == before
    assert co.pushed() == ({"lib-b": {"b.txt": "lib-b==1.1.0"}} if several else {})


def test_a_failed_push_from_another_branch_leaves_base_as_it_is(co):
    _git(co.work, "checkout", "-q", "-b", "topic")
    co.write("a.txt", "lib-a==1.0.0\n# topic\n")
    _git(co.work, "commit", "-qam", "chore: topic")
    _hook(co, "pre-push", "! git log -1 --format=%s | grep -q lib-a")
    units, _ = _engine_run(co, "push", ["echo x > new.txt"])
    assert _statuses(units) == ["error"]
    assert _git(co.work, "branch", "--show-current") == "main"
    assert co.status() == [] and co.read("a.txt") == "lib-a==1.0.0\n"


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


@pytest.mark.parametrize(
    "extra",
    [
        ["--dry-run"],
        ["--dry-run", "--summary"],
        ["--no-commit"],
        ["--branch", "bump/other"],
        ["--title", "fix: other"],
    ],
)
def test_publish_rejects_incompatible_flags_without_side_effects(co, monkeypatch, extra):
    rc, units = co.plan({"file": "a.txt"})
    assert rc == 0 and _statuses(units) == ["changed"]
    path = co.tmp / "plan.json"
    path.write_text(json.dumps(co.report), encoding="utf-8")
    summary = co.tmp / "summary.md"
    argv = [*extra, str(summary)] if extra[-1] == "--summary" else extra

    work_refs_before = _git(co.work, "for-each-ref", "--format=%(refname) %(objectname)")
    forge_calls = []

    class ForbiddenForge:
        def __getattr__(self, name):
            def _record(*args, **kwargs):
                forge_calls.append(name)
                return getattr(co.client, name)(*args, **kwargs)

            return _record

    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: ForbiddenForge())

    with pytest.raises(SystemExit) as stopped:
        co._cli("--publish", str(path), *argv)
    assert stopped.value.code == 2
    assert not summary.exists()
    assert co.read("a.txt") == "lib-a==1.1.0\n"
    assert _git(co.work, "for-each-ref", "--format=%(refname) %(objectname)") == work_refs_before
    assert co.pushed() == {}
    assert co.prs() == []
    assert forge_calls == []
