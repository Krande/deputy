"""CLI wiring for release-watch groups, --pin, --json, --no-commit and --publish."""

from __future__ import annotations

import json

import pytest

from deputy import cli
from deputy.release_watch_plan import SCHEMA

TOML = """\
[[release_watch]]
name = "plain"
repo = "owner/plain"
file = "requirements.txt"
pattern = 'plain==([0-9.]+)'

[[release_watch]]
name = "app"
repo = "owner/app"
aliases = ["application"]
file = "env.toml"
pattern = 'app = "==([^"]+)"'

[[release_watch]]
name = "lib"
repo = "owner/lib"
file = "env.toml"
pattern = 'lib = "==([^"]+)"'

[[release_watch]]
name = "gated"
repo = "owner/gated"
file = "env.toml"
pattern = 'gated = "==([^"]+)"'
available = { conda = { channel = "conda-forge", package = "gated" } }

[[release_watch_group]]
name = "stack"
targets = ["app", "lib"]
branch = "bump/stack"
"""


@pytest.fixture
def cfg_file(tmp_path):
    p = tmp_path / "deputy.toml"
    p.write_text(TOML, encoding="utf-8")
    return str(p)


@pytest.fixture
def calls(monkeypatch):
    rec = {"legacy": [], "units": []}

    def fake_release_watch(targets, client, **kwargs):
        rec["legacy"].append([t["name"] for t in targets])
        return 0

    def fake_run_units(units, engine):
        rec["units"].append(units)
        rec["engine"] = engine
        return 0, {"schema": SCHEMA, "mode": engine.mode, "units": []}

    monkeypatch.setattr(cli, "release_watch", fake_release_watch)
    monkeypatch.setattr(cli, "run_units", fake_run_units)
    monkeypatch.setenv("GH_TOKEN", "x")
    return rec


def test_group_runs_through_the_engine(calls, cfg_file):
    assert cli.main(["release-watch", "--config", cfg_file, "--group", "stack"]) == 0
    (units,) = calls["units"]
    assert [(u.kind, u.name, u.targets, u.branch) for u in units] == [
        ("group", "stack", ["app", "lib"], "bump/stack")
    ]
    assert calls["engine"].mode == "push"
    assert calls["legacy"] == []


def test_all_splits_groups_engine_targets_and_legacy_targets(calls, cfg_file):
    cli.main(["release-watch", "--config", cfg_file, "--all", "--dry-run"])
    # grouped targets are not bumped on their own; a plain target keeps the old flow
    assert calls["legacy"] == [["plain"]]
    (units,) = calls["units"]
    assert [u.name for u in units] == ["stack", "gated"]
    assert calls["engine"].mode == "dry-run"


def test_json_routes_every_target_through_the_engine(calls, cfg_file, capsys):
    cli.main(["release-watch", "--config", cfg_file, "--target", "plain", "--json"])
    assert calls["legacy"] == []
    assert json.loads(capsys.readouterr().out)["schema"] == SCHEMA


def test_pin_only_no_commit_pass_through(calls, cfg_file):
    cli.main(
        [
            "release-watch", "--config", cfg_file, "--group", "stack",
            "--pin", "application=1.2.3", "--only", "--no-commit",
        ]
    )  # fmt: skip
    eng = calls["engine"]
    assert eng.pins == {"app": "1.2.3"} and eng.only is True and eng.mode == "no-commit"


def test_branch_and_title_override(calls, cfg_file):
    cli.main(
        [
            "release-watch", "--config", cfg_file, "--group", "stack",
            "--branch", "other", "--title", "fix: {summary}",
        ]
    )  # fmt: skip
    (unit,) = calls["units"][0]
    assert unit.branch == "other" and unit.pr_title == "fix: {summary}"


@pytest.mark.parametrize(
    ("flag", "value", "attr"),
    [
        ("--branch", "other", "branch"),
        ("--title", "fix: {summary}", "pr_title"),
    ],
)
def test_branch_and_title_override_plain_target(calls, cfg_file, flag, value, attr):
    assert cli.main(["release-watch", "--config", cfg_file, "--target", "plain", flag, value]) == 0
    assert calls["legacy"] == []
    (unit,) = calls["units"][0]
    assert unit.kind == "target" and unit.name == "plain"
    assert getattr(unit, attr) == value


def test_summary_is_appended(calls, cfg_file, tmp_path):
    out = tmp_path / "summary.md"
    out.write_text("before\n", encoding="utf-8")
    cli.main(["release-watch", "--config", cfg_file, "--group", "stack", "--summary", str(out)])
    text = out.read_text(encoding="utf-8")
    assert text.startswith("before\n") and "deputy release-watch (push)" in text


@pytest.mark.parametrize(
    "argv",
    [
        ["--group", "stack", "--pin", "nope=1.0.0"],  # unknown target
        ["--group", "stack", "--pin", "gated=1.0.0"],  # not part of this run
        ["--group", "stack", "--pin", "app"],  # malformed
        ["--group", "stack", "--only"],  # --only without --pin
        ["--group", "stack", "--dry-run", "--no-commit"],
        ["--all", "--group", "stack"],
        ["--all", "--branch", "x"],  # --branch needs a single unit
        ["--target", "plain", "--target", "gated", "--branch", "x"],
        ["--target", "plain", "--target", "app", "--title", "x"],
        ["--publish", "r.json", "--group", "stack"],
        ["--publish", "r.json", "--dry-run"],
        ["--publish", "r.json", "--no-commit"],
        ["--publish", "r.json", "--branch", "x"],
        ["--publish", "r.json", "--title", "x"],
    ],
)
def test_usage_errors(calls, cfg_file, argv):
    with pytest.raises(SystemExit):
        cli.main(["release-watch", "--config", cfg_file, *argv])


def test_unknown_group_raises(calls, cfg_file):
    with pytest.raises(KeyError):
        cli.main(["release-watch", "--config", cfg_file, "--group", "nope"])


def test_publish_reads_the_report(monkeypatch, cfg_file, tmp_path, capsys):
    seen = {}

    def fake_publish(report, client, **kwargs):
        seen["report"] = report
        return 0, {"schema": SCHEMA, "mode": "publish", "units": []}

    monkeypatch.setattr(cli, "publish_report", fake_publish)
    monkeypatch.setenv("GH_TOKEN", "x")
    report = tmp_path / "plan.json"
    report.write_text(json.dumps({"schema": SCHEMA, "mode": "no-commit", "units": []}))
    rc = cli.main(["release-watch", "--config", cfg_file, "--publish", str(report), "--json"])
    assert rc == 0
    assert seen["report"]["mode"] == "no-commit"
    assert json.loads(capsys.readouterr().out)["mode"] == "publish"
