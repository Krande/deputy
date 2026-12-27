"""Which environment variables release-watch's ``run`` commands get."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from deputy import cli
from deputy.release_watch_plan import (
    MODE_NO_COMMIT,
    ReleaseWatchEngine,
    run_units,
    unit_for_group,
    unit_for_target,
)
from fakes import FakeAvailability, FakeGitHubClient

TOKENS = {
    "GH_TOKEN": "fake-gh-value",
    "GITHUB_TOKEN": "fake-github-value",
    "DEPUTY_UPSTREAM_TOKEN": "fake-upstream-value",
}
TARGET = {
    "name": "lib",
    "repo": "owner/lib",
    "file": "pins.txt",
    "pattern": r"lib==([0-9.]+)",
    "run": ["check-it"],
}
GROUP = {"name": "stack", "targets": ["lib"], "run": ["check-it", "check-again"]}


def _client() -> FakeGitHubClient:
    client = FakeGitHubClient()
    client.releases["owner/lib"] = "v1.1.0"
    return client


@pytest.fixture
def run(tmp_path):
    """Run one unit; returns (the environment of each command, the log lines, the report)."""

    def _run(unit, *, env, targets=(TARGET,), run_cmd=None):
        (tmp_path / "pins.txt").write_text("lib==1.0.0\n", encoding="utf-8")
        envs: list[dict[str, str]] = []
        logs: list[str] = []

        def fake_cmd(cmd, cwd, cmd_env):
            envs.append(dict(cmd_env))
            return 0, ""

        engine = ReleaseWatchEngine(
            {t["name"]: t for t in targets},
            _client(),
            availability=FakeAvailability(),
            repo_dir=str(tmp_path),
            mode=MODE_NO_COMMIT,
            run_cmd=run_cmd or fake_cmd,
            changed_files=lambda d: set(),
            log=logs.append,
            env=env,
        )
        rc, report = run_units([unit], engine)
        assert rc == 0, report
        assert engine.env == env  # deputy's own copy keeps every token
        return envs, logs, report

    return _run


def _withheld_lines(logs):
    return [line for line in logs if "run_env" in line]


@pytest.mark.parametrize("name", TOKENS)
def test_each_api_token_is_withheld(run, name):
    envs, logs, _ = run(unit_for_group(GROUP), env={"PATH": "/bin", name: TOKENS[name]})
    assert len(envs) == 2
    assert all(name not in env for env in envs)
    (line,) = _withheld_lines(logs)  # once for the unit, not once per command
    assert name in line and line.startswith("[stack]")
    assert TOKENS[name] not in "\n".join(logs)


def test_ordinary_variables_and_deputys_own_still_arrive(run):
    (env, _), _, _ = run(unit_for_group(GROUP), env={"PATH": "/bin", "CHANNEL": "main", **TOKENS})
    assert env.pop("DEPUTY_TMPDIR")
    assert env == {"PATH": "/bin", "CHANNEL": "main", "DEPUTY_VERSION_LIB": "1.1.0"}


@pytest.mark.parametrize(
    "available",
    [
        {"conda": {"channel": "c", "package": "p", "token_env": "READ_TOKEN"}},
        {"conda": [{"channel": "c", "package": "p"}, {"token_env": "READ_TOKEN"}]},
        {"image": {"ref": "registry.example/p", "token_env": "READ_TOKEN"}},
    ],
    ids=["conda", "conda-list", "image"],
)
def test_a_token_env_variable_of_any_target_is_withheld(run, available):
    # Another target's token: the environment is the same for every unit.
    other = {"name": "other", "available": available}
    env = {"READ_TOKEN": "fake-read-value", "CHANNEL": "main"}
    (cmd_env,), logs, _ = run(unit_for_target(TARGET), env=env, targets=(TARGET, other))
    assert "READ_TOKEN" not in cmd_env and cmd_env["CHANNEL"] == "main"
    (line,) = _withheld_lines(logs)
    assert "READ_TOKEN" in line and "fake-read-value" not in "\n".join(logs)


@pytest.mark.parametrize(
    "unit",
    [
        unit_for_group({**GROUP, "run_env": ["GH_TOKEN"]}),
        unit_for_target({**TARGET, "run_env": ["GH_TOKEN"]}),
    ],
    ids=["group", "ungrouped-target"],
)
def test_run_env_passes_on_what_it_names_and_nothing_else(run, unit):
    envs, logs, _ = run(unit, env=dict(TOKENS))
    for env in envs:
        assert env["GH_TOKEN"] == TOKENS["GH_TOKEN"]
        assert "GITHUB_TOKEN" not in env and "DEPUTY_UPSTREAM_TOKEN" not in env
    (line,) = _withheld_lines(logs)
    assert "GITHUB_TOKEN" in line and "DEPUTY_UPSTREAM_TOKEN" in line
    assert "GH_TOKEN" not in line
    assert not any(value in "\n".join(logs) for value in TOKENS.values())


def test_a_run_env_name_that_is_not_set_stays_unset(run):
    unit = unit_for_target({**TARGET, "run_env": ["GH_TOKEN", "NOT_SET"]})
    (env,), logs, _ = run(unit, env={"PATH": "/bin"})
    assert "GH_TOKEN" not in env and "NOT_SET" not in env
    assert _withheld_lines(logs) == []


def test_an_empty_token_is_not_reported_as_withheld(run):
    (env,), logs, _ = run(unit_for_target(TARGET), env={"GH_TOKEN": ""})
    assert "GH_TOKEN" not in env
    assert _withheld_lines(logs) == []


def test_nothing_is_logged_without_run_commands(run):
    unit = unit_for_target({**TARGET, "run": [], "run_env": ["GH_TOKEN"]})
    envs, logs, _ = run(unit, env=dict(TOKENS))
    assert envs == [] and _withheld_lines(logs) == []


@pytest.mark.parametrize("value", ["GH_TOKEN", [""], [" "], [1], [["GH_TOKEN"]], {"a": "b"}, True])
def test_an_invalid_run_env_names_the_key_and_the_place(value):
    with pytest.raises(KeyError, match="group 'stack': run_env must be a list of non-empty"):
        unit_for_group({**GROUP, "run_env": value})
    with pytest.raises(KeyError, match="target 'lib': run_env must be a list of non-empty"):
        unit_for_target({**TARGET, "run_env": value})


# ── through the command line, git and the real shell ─────────────────────────

TOML = """\
[[release_watch]]
name = "lib"
repo = "owner/lib"
file = "pins.txt"
pattern = 'lib==([0-9.]+)'
"""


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
    (work / "pins.txt").write_text("lib==1.0.0\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "chore: start")
    _git(work, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.fixture
def cli_run(tmp_path, repo, monkeypatch):
    """Run ``release-watch --all`` with ``toml`` appended to the target's table."""
    clients: dict[str, FakeGitHubClient] = {}

    def make_client(token, *args, **kwargs):
        return clients.setdefault(token, _client())

    monkeypatch.setattr(cli, "RestGitHubClient", make_client)
    monkeypatch.delenv("DEPUTY_UPSTREAM_API_URL", raising=False)
    for name, value in TOKENS.items():
        monkeypatch.setenv(name, value)
    config = tmp_path / "deputy.toml"

    def _run(toml, *flags):
        config.write_text(TOML + toml, encoding="utf-8")
        argv = ["release-watch", "--all", "--config", str(config), "--repo-dir", str(repo)]
        return cli.main([*argv, *flags]), clients

    return _run


ECHO = """run = ['echo "[$GH_TOKEN|$GITHUB_TOKEN|$DEPUTY_UPSTREAM_TOKEN|$DEPUTY_VERSION_LIB]"']\n"""


def test_the_shell_gets_no_token_and_deputy_opens_its_pr_with_it(cli_run, capfd):
    rc, clients = cli_run(ECHO, "--json")
    out, err = capfd.readouterr()
    assert rc == 0
    # git writes to the same stdout; the report is the document at its end.
    unit = json.loads(out[out.index('{\n  "schema"') :])["units"][0]
    assert unit["commands"][0]["output"] == "[|||1.1.0]\n"
    assert not any(value in out + err for value in TOKENS.values())
    assert unit["pr"]["action"] == "opened"
    assert [pr.head for pr in clients[TOKENS["GH_TOKEN"]].pulls] == ["deputy/release-watch/lib"]
    assert {name: os.environ[name] for name in TOKENS} == TOKENS


def test_the_shell_gets_a_token_that_run_env_names(cli_run, capfd):
    rc, _ = cli_run(ECHO + 'run_env = ["GH_TOKEN"]\n')
    assert rc == 0
    assert f"[{TOKENS['GH_TOKEN']}|||1.1.0]" in capfd.readouterr().out


@pytest.mark.parametrize("run_line", ["", 'run = ["true"]\n'], ids=["without-run", "with-run"])
def test_an_invalid_run_env_stops_the_command_line(cli_run, capsys, run_line):
    with pytest.raises(SystemExit) as exc:
        cli_run(run_line + 'run_env = "GH_TOKEN"\n')
    assert exc.value.code == 2
    assert "target 'lib': run_env must be a list of non-empty strings" in capsys.readouterr().err


def test_run_env_of_a_target_inside_a_group_is_unused_like_its_run(cli_run, capfd):
    group = '\n[[release_watch_group]]\nname = "stack"\ntargets = ["lib"]\n' + ECHO
    rc, _ = cli_run('run = ["false"]\nrun_env = ["GH_TOKEN"]\n' + group)
    assert rc == 0
    assert "[|||1.1.0]" in capfd.readouterr().out
