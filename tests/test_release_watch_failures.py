"""release-watch: a failing target is contained, in a real checkout with a real origin."""

from __future__ import annotations

import subprocess
import urllib.error

import pytest

from deputy import cli
from deputy.flows import release_watch
from deputy.github import GitHubError
from deputy.gitutils import commit_to_branch
from deputy.release_watch_plan import (
    ReleaseWatchEngine,
    run_units,
    unit_for_group,
    unit_for_target,
)
from fakes import FakeGitHubClient

NAMES = ("lib-a", "lib-b", "lib-c")


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    _git(tmp_path, "init", "-q", "-b", "main", "work")
    work = tmp_path / "work"
    _git(work, "config", "user.name", "Some Dev")
    _git(work, "config", "user.email", "dev@example.com")
    for name in NAMES:
        (work / f"{name}.txt").write_text(f"{name}==1.0.0\n")
    (work / "notes.txt").write_text("notes\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "chore: start")
    _git(work, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.fixture
def client(tmp_path):
    client = FakeGitHubClient()
    client.origin = str(tmp_path / "origin.git")
    for name in NAMES:
        client.releases[f"owner/{name}"] = "v1.1.0"
    return client


def _target(name, **over):
    return {
        "name": name,
        "repo": f"owner/{name}",
        "file": f"{name}.txt",
        "pattern": r"==([0-9.]+)",
    } | over


TARGETS = [_target(name) for name in NAMES]


def _reject_commits_of(repo, name):
    """A hook that fails `git commit` once ``name``'s file is staged."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n! git diff --cached --name-only | grep -qx '{name}.txt'\n")
    hook.chmod(0o755)


def _pushed(repo) -> dict[str, list[str]]:
    """Each bump branch on the origin, with the files it changes against main."""
    refs = _git(repo, "ls-remote", "--heads", "origin").splitlines()
    out = {}
    for line in refs:
        sha, ref = line.split("\t")
        if ref != "refs/heads/main":
            out[ref.rsplit("/", 1)[1]] = _git(
                repo, "diff", "--name-only", f"origin/main...{sha}"
            ).split()
    return out


def _assert_clean_on_main(repo):
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


ONLY_B_FAILED = {"lib-a": ["lib-a.txt"], "lib-c": ["lib-c.txt"]}


# ── one target per PR (flows.release_watch) ───────────────────────────────────


def _api_error(client, repo):
    real = client.latest_release

    def latest_release(name):
        if name == "owner/lib-b":
            raise GitHubError("GET .../releases/latest failed: HTTP 500", status=500)
        return real(name)

    client.latest_release = latest_release


def _no_version(client, repo):
    client.releases["owner/lib-b"] = "nightly"


def _missing_file(client, repo):
    _git(repo, "rm", "-q", "lib-b.txt")
    _git(repo, "commit", "-qm", "chore: drop")
    _git(repo, "push", "-q")


def _failed_commit(client, repo):
    _reject_commits_of(repo, "lib-b")


FAILURES = [
    (_api_error, "HTTP 500"),
    (_no_version, "not a version: 'nightly'"),
    (_missing_file, "No such file"),
    (_failed_commit, "returned non-zero exit status"),
]


@pytest.mark.parametrize(("break_it", "message"), FAILURES)
def test_a_failing_target_is_named_and_the_others_run(repo, client, capsys, break_it, message):
    break_it(client, repo)
    assert release_watch(TARGETS, client, repo_dir=str(repo)) == 1
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("[lib-b] error:")]
    assert message in line
    # lib-c's branch holds its own change only, none of lib-b's.
    assert _pushed(repo) == ONLY_B_FAILED
    assert [pr.head.rsplit("/", 1)[1] for pr in client.pulls] == ["lib-a", "lib-c"]
    _assert_clean_on_main(repo)


def test_a_failure_between_two_writes_puts_the_first_file_back(repo, client):
    def writer(path, text):
        if path.endswith("lib-c.txt"):
            raise PermissionError(13, "Permission denied", path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    target = _target("lib-b", files=["lib-b.txt", "lib-c.txt"])
    del target["file"]
    assert release_watch([target], client, repo_dir=str(repo), writer=writer) == 1
    _assert_clean_on_main(repo)


def test_only_the_failed_targets_files_are_put_back(repo, client):
    _reject_commits_of(repo, "lib-b")
    (repo / "notes.txt").write_text("edited\n")
    (repo / "new.txt").write_text("untracked\n")
    (repo / "lib-b.txt").write_text("lib-b==1.0.0\n# edited\n")
    assert release_watch([_target("lib-b")], client, repo_dir=str(repo)) == 1
    assert (repo / "notes.txt").read_text() == "edited\n"
    assert (repo / "new.txt").read_text() == "untracked\n"
    # An edit that was there before the run survives; the bump does not.
    assert (repo / "lib-b.txt").read_text() == "lib-b==1.0.0\n# edited\n"


def test_a_file_git_ignores_is_not_deleted(repo, client):
    (repo / ".git" / "info" / "exclude").write_text("ignored.txt\n")
    (repo / "ignored.txt").write_text("lib-b==1.0.0\n")
    target = _target("lib-b", file="ignored.txt")
    assert release_watch([target], client, repo_dir=str(repo)) == 1  # git add refuses it
    assert (repo / "ignored.txt").read_text() == "lib-b==1.0.0\n"


def test_a_configuration_error_still_ends_the_run(repo, client):
    broken = _target("lib-b", files=["lib-b.txt"])  # file and files
    with pytest.raises(KeyError):
        release_watch([broken, _target("lib-c")], client, repo_dir=str(repo))
    assert _pushed(repo) == {}


def test_a_base_that_cannot_be_checked_out_does_not_entangle_targets(repo, client):
    # The commit succeeds, then `checkout <base>` fails. HEAD must not stay on
    # the bump branch, or the next target would carry this one's commit.
    assert release_watch(TARGETS[:2], client, repo_dir=str(repo), base="absent") == 1
    assert _pushed(repo) == {"lib-a": ["lib-a.txt"], "lib-b": ["lib-b.txt"]}
    _assert_clean_on_main(repo)


def test_a_missing_base_leaves_a_detached_checkout_where_it_was(repo):
    _git(repo, "checkout", "-q", "--detach")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "lib-a.txt").write_text("lib-a==1.1.0\n")
    with pytest.raises(subprocess.CalledProcessError):
        commit_to_branch(str(repo), "bump/a", ["lib-a.txt"], "chore: a", base="absent")
    assert _git(repo, "rev-parse", "HEAD") == before
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"


# ── groups and the plan/apply engine ──────────────────────────────────────────


def _engine(repo, client, targets=TARGETS):
    return ReleaseWatchEngine(
        {t["name"]: t for t in targets}, client, repo_dir=str(repo), log=lambda msg: None
    )


def _units(targets=TARGETS):
    return [unit_for_group({"name": t["name"], "targets": [t["name"]]}) for t in targets]


@pytest.mark.parametrize(("break_it", "message"), FAILURES)
def test_a_failing_group_does_not_stop_the_groups_after_it(repo, client, break_it, message):
    break_it(client, repo)
    rc, report = run_units(_units(), _engine(repo, client))
    assert rc == 1
    assert [u["status"] for u in report["units"]] == ["changed", "error", "changed"]
    assert message in report["units"][1]["error"]
    assert _pushed(repo) == ONLY_B_FAILED
    _assert_clean_on_main(repo)


@pytest.mark.parametrize(
    "over", [{"file": "."}, {"pattern": "("}], ids=["unreadable-file", "bad-pattern"]
)
def test_resolve_reports_what_is_wrong_with_one_target(repo, client, over):
    targets = [_target("lib-b", **over), _target("lib-c")]
    rc, report = run_units(_units(targets), _engine(repo, client, targets))
    assert rc == 1
    assert [u["targets"][0]["status"] for u in report["units"]] == ["error", "ok"]


def test_a_network_error_while_opening_the_pr_is_that_units_error(repo, client):
    real = client.create_pull_request

    def create(**kw):
        if kw["head"].endswith("lib-b"):
            raise urllib.error.URLError("connection refused")
        return real(**kw)

    client.create_pull_request = create
    _, report = run_units([unit_for_target(t) for t in TARGETS], _engine(repo, client))
    assert [u["status"] for u in report["units"]] == ["changed", "error", "changed"]
    assert "connection refused" in report["units"][1]["error"]
    _assert_clean_on_main(repo)


def test_files_the_run_commands_made_do_not_outlive_a_failed_commit(repo, client):
    _reject_commits_of(repo, "lib-b")
    units = _units(TARGETS[1:])
    units[0].run = ["echo locked > lib-b.lock"]
    _, report = run_units(units, _engine(repo, client))
    assert report["units"][0]["status"] == "error"
    assert not (repo / "lib-b.lock").exists()
    assert _pushed(repo) == {"lib-c": ["lib-c.txt"]}
    _assert_clean_on_main(repo)


def test_groups_run_after_a_failed_ungrouped_target(repo, client, tmp_path, monkeypatch, capsys):
    config = tmp_path / "deputy.toml"
    tables = [
        f'[[release_watch]]\nname = "{t["name"]}"\nrepo = "{t["repo"]}"\n'
        f"file = \"{t['file']}\"\npattern = '{t['pattern']}'\n"
        for t in TARGETS[1:]
    ]
    config.write_text(
        "\n".join([*tables, '[[release_watch_group]]\nname = "stack"\ntargets = ["lib-c"]\n'])
    )
    client.releases["owner/lib-b"] = "nightly"
    monkeypatch.delenv("DEPUTY_UPSTREAM_API_URL", raising=False)
    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: client)
    argv = ["release-watch", "--all", "--config", str(config), "--repo-dir", str(repo)]
    assert cli.main(argv) == 1
    assert "[lib-b] error: not a version: 'nightly'" in capsys.readouterr().out
    assert _pushed(repo) == {"stack": ["lib-c.txt"]}
