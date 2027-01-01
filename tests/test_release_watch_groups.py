"""release-watch's plan/apply engine: groups, follows, gates, run commands, pins."""

from __future__ import annotations

import json
import subprocess

import pytest

from deputy.github import Release
from deputy.release_watch_plan import (
    MODE_DRY_RUN,
    MODE_NO_COMMIT,
    MODE_PUSH,
    SCHEMA,
    ReleaseWatchEngine,
    publish_report,
    render_summary,
    run_units,
    unit_for_group,
    unit_for_target,
)
from fakes import FakeAvailability, FakeGitHubClient

CHANNEL = "https://conda.example/main"
KERNEL_IMAGE = "registry.example/team/kernel-base"

MANIFEST = """\
app_ref = "v1.0.0"
kernel_image = "registry.example/team/kernel-base:0.5.0"

[pins]
app = "1.0.0"
kernel = "0.5.0"
plugin-a = "2.0.0"

[[ui]]
package = "plugin-a-ui"
version = "2.0.0"

[[ui]]
package = "plugin-a-ui"
version = "2.0.0"
"""

ENV = """\
app = "==1.0.0"
kernel = "==0.5.0"
plugin-a = "==2.0.0"
"""

TARGETS = [
    {
        "name": "app",
        "repo": "owner/app",
        "aliases": ["application"],
        "locations": [
            {"file": "manifest.toml", "pattern": r'(?m)^app_ref = "v([^"]+)"'},
            {"file": "manifest.toml", "pattern": r'(?m)^app = "([^"]+)"'},
            {"file": "env.toml", "pattern": r'(?m)^app = "==([^"]+)"'},
        ],
        "available": {"conda": {"channel": CHANNEL, "package": "app"}},
    },
    {
        "name": "kernel",
        "repo": "owner/kernel",
        "locations": [
            {"file": "manifest.toml", "pattern": r'(?m)^kernel = "([^"]+)"'},
            {"file": "manifest.toml", "pattern": r'(?m)^kernel_image = "[^:]+:([^"]+)"'},
            {"file": "env.toml", "pattern": r'(?m)^kernel = "==([^"]+)"'},
        ],
        "follows": {
            "target": "app",
            "file": "build/Dockerfile",
            "pattern": r"KERNEL_IMAGE=[^:]+:(\S+)",
            "range": {"file": "deps.toml", "pattern": r'(?m)^kernel = "([^"]+)"'},
        },
        "available": {
            "conda": {"channel": CHANNEL, "package": "kernel"},
            "image": KERNEL_IMAGE,
        },
    },
    {
        "name": "plugin-a",
        "source": "conda",
        "display_name": "plugin-a(-ui)",
        "release_url": "https://example.test/plugin-a/releases/v{version}",
        "aliases": ["plugin-a-ui"],
        "locations": [
            {"file": "manifest.toml", "pattern": r'(?m)^plugin-a = "([^"]+)"'},
            {"file": "manifest.toml", "pattern": r'package = "plugin-a-ui"\nversion = "([^"]+)"'},
            {"file": "env.toml", "pattern": r'(?m)^plugin-a = "==([^"]+)"'},
        ],
        "available": {"conda": {"channel": CHANNEL, "package": ["plugin-a", "plugin-a-ui"]}},
    },
]

GROUP = {
    "name": "stack",
    "targets": ["app", "kernel", "plugin-a"],
    "branch": "bump/stack",
    "pr_title": "fix: {summary}",
    "labels": ["release-auto"],
    "label_on_update": False,
    "run": ["lock-it", "check-it"],
    "pr_body": "Review the release notes before merging.",
}


def _upstream_app(client: FakeGitHubClient, version: str, kernel: str, rng: str) -> None:
    tag = f"v{version}"
    client.files[("owner/app", tag, "build/Dockerfile")] = (
        f"FROM x\nARG KERNEL_IMAGE=registry.example/team/kernel-base:{kernel}\n"
    )
    client.files[("owner/app", tag, "deps.toml")] = f'[deps]\nkernel = "{rng}"\n'


@pytest.fixture
def world(tmp_path):
    (tmp_path / "manifest.toml").write_text(MANIFEST, encoding="utf-8")
    (tmp_path / "env.toml").write_text(ENV, encoding="utf-8")
    client = FakeGitHubClient()
    client.releases["owner/app"] = "v1.1.0"
    client.release_meta[("owner/app", "v1.1.0")] = Release(
        "v1.1.0", url="https://example.test/app/v1.1.0", date="2026-01-02T03:04:05Z"
    )
    client.tags["owner/app"] = ["v1.1.0", "v1.0.5", "v1.0.0"]
    client.tags["owner/kernel"] = ["v0.6.0", "v0.5.0", "v0.7.0"]
    _upstream_app(client, "1.1.0", "0.6.0", ">=0.6.0,<0.7")
    _upstream_app(client, "1.0.5", "0.5.0", ">=0.5.0,<0.6")
    _upstream_app(client, "1.0.0", "0.5.0", ">=0.5.0,<0.6")
    avail = FakeAvailability()
    avail.publish(CHANNEL, "app", "1.0.0", "1.0.5", "1.1.0")
    avail.publish(CHANNEL, "kernel", "0.5.0", "0.6.0", "0.7.0")
    avail.publish(CHANNEL, "plugin-a", "2.0.0", "2.1.0", "2.2.0-rc.1", date="2026-01-01T00:00:00Z")
    avail.publish(CHANNEL, "plugin-a-ui", "2.0.0", "2.1.0")
    avail.images |= {f"{KERNEL_IMAGE}:0.5.0", f"{KERNEL_IMAGE}:0.6.0", f"{KERNEL_IMAGE}:0.7.0"}

    class World:
        pass

    w = World()
    w.dir, w.client, w.avail = tmp_path, client, avail
    w.commits, w.commands, w.restored = [], [], []
    w.extra_changed: set[str] = set()
    w.cmd_rc = {}

    def run_cmd(cmd, cwd, env):
        w.commands.append((cmd, cwd, dict(env)))
        if cmd == "lock-it":
            w.extra_changed.add("env.lock")
        rc = w.cmd_rc.get(cmd, 0)
        return rc, f"ran {cmd}\n" + ("solver: kernel <0.6 conflicts\n" if rc else "")

    def commit_fn(cwd, branch, paths, message, *, base, push):
        w.commits.append({"branch": branch, "paths": list(paths), "message": message, "base": base})

    def engine(mode=MODE_PUSH, **kw):
        return ReleaseWatchEngine(
            {t["name"]: t for t in TARGETS},
            client,
            availability=avail,
            repo_dir=str(tmp_path),
            mode=mode,
            run_cmd=run_cmd,
            changed_files=lambda d: set(w.extra_changed),
            restore=lambda d, paths: w.restored.append(list(paths)),
            commit_fn=commit_fn,
            log=lambda msg: None,
            env={"PATH": "/bin"},
            **kw,
        )

    w.engine = engine
    w.read = lambda f: (tmp_path / f).read_text(encoding="utf-8")
    return w


def _targets(report):
    (unit,) = report["units"]
    return {t["name"]: t for t in unit["targets"]}


def test_dry_run_reports_the_whole_group_and_writes_nothing(world):
    rc, report = run_units([unit_for_group(GROUP)], world.engine(MODE_DRY_RUN))
    assert rc == 0
    assert report["schema"] == SCHEMA and report["mode"] == "dry-run"
    (unit,) = report["units"]
    assert unit["status"] == "changed"
    assert unit["title"] == "fix: app 1.1.0, kernel 0.6.0, plugin-a(-ui) 2.1.0"
    assert unit["branch"] == "bump/stack"
    assert unit["files"] == ["manifest.toml", "env.toml"]
    t = _targets(report)
    assert t["app"] | {"notes": []} == {
        "name": "app",
        "repo": "owner/app",
        "source": "github",
        "from": "1.0.0",
        "to": "1.1.0",
        "tag": "v1.1.0",
        "url": "https://example.test/app/v1.1.0",
        "date": "2026-01-02T03:04:05Z",
        "status": "ok",
        "forced": False,
        "follows": None,
        "notes": [],
    }
    assert t["kernel"]["status"] == "ok" and t["kernel"]["to"] == "0.6.0"
    assert t["kernel"]["follows"] == "app" and t["kernel"]["tag"] == "v0.6.0"
    # a prerelease on the channel is not "latest"
    assert t["plugin-a"]["to"] == "2.1.0"
    assert t["plugin-a"]["url"] == "https://example.test/plugin-a/releases/v2.1.0"
    assert t["plugin-a"]["date"] == "2026-01-01T00:00:00Z"
    assert world.read("manifest.toml") == MANIFEST
    assert world.commands == [] and world.commits == []
    json.dumps(report)  # machine-readable as-is


def test_push_rewrites_runs_commits_and_opens_one_pr(world):
    rc, report = run_units([unit_for_group(GROUP)], world.engine())
    assert rc == 0
    manifest = world.read("manifest.toml")
    assert 'app_ref = "v1.1.0"' in manifest
    assert 'kernel_image = "registry.example/team/kernel-base:0.6.0"' in manifest
    assert manifest.count('version = "2.1.0"') == 2  # both -ui rows
    assert world.read("env.toml") == 'app = "==1.1.0"\nkernel = "==0.6.0"\nplugin-a = "==2.1.0"\n'
    assert [c[0] for c in world.commands] == ["lock-it", "check-it"]
    env = world.commands[0][2]
    assert env["DEPUTY_VERSION_APP"] == "1.1.0"
    assert env["DEPUTY_VERSION_PLUGIN_A"] == "2.1.0"
    assert env["DEPUTY_TMPDIR"]
    (commit,) = world.commits
    assert commit["branch"] == "bump/stack"
    assert commit["paths"] == ["manifest.toml", "env.toml", "env.lock"]
    assert commit["message"] == "fix: app 1.1.0, kernel 0.6.0, plugin-a(-ui) 2.1.0"
    (pr,) = world.client.pulls
    assert pr.head == "bump/stack"
    assert "<!-- deputy-release-watch-group:stack -->" in pr.body
    assert "Review the release notes before merging." in pr.body
    assert world.client.added_labels == ["release-auto"]
    unit = report["units"][0]
    assert unit["pr"] == {"number": pr.number, "url": pr.url, "action": "opened"}
    assert [c["returncode"] for c in unit["commands"]] == [0, 0]


def test_rerun_updates_the_same_pr_without_relabelling(world):
    run_units([unit_for_group(GROUP)], world.engine())
    (world.dir / "manifest.toml").write_text(MANIFEST, encoding="utf-8")
    (world.dir / "env.toml").write_text(ENV, encoding="utf-8")
    _, report = run_units([unit_for_group(GROUP)], world.engine())
    assert len(world.client.pulls) == 1
    assert report["units"][0]["pr"]["action"] == "updated"
    assert world.client.added_labels == ["release-auto"]  # not added a second time


def test_waiting_target_is_held_and_its_follower_stays(world):
    del world.avail.conda[(CHANNEL, "app")]["1.1.0"]
    _, report = run_units([unit_for_group(GROUP)], world.engine(MODE_DRY_RUN))
    t = _targets(report)
    assert t["app"]["status"] == "waiting"
    assert any("not on https://conda.example/main yet" in n for n in t["app"]["notes"])
    assert any("held at 1.0.0" in n for n in t["app"]["notes"])
    # kernel follows app's CURRENT release, whose Dockerfile names the pinned kernel
    assert t["kernel"]["status"] == "not-newer"
    assert t["plugin-a"]["status"] == "ok"
    unit = report["units"][0]
    assert unit["status"] == "changed"
    assert unit["title"] == "fix: plugin-a(-ui) 2.1.0"


def test_on_waiting_wait_holds_the_whole_group(world):
    del world.avail.conda[(CHANNEL, "plugin-a-ui")]["2.1.0"]
    rc, report = run_units([unit_for_group(GROUP | {"on_waiting": "wait"})], world.engine())
    assert rc == 0  # waiting is not an error
    unit = report["units"][0]
    assert unit["status"] == "waiting"
    assert _targets(report)["plugin-a"]["status"] == "waiting"
    assert world.read("manifest.toml") == MANIFEST
    assert world.commits == []


def test_image_gate(world):
    world.avail.images.discard(f"{KERNEL_IMAGE}:0.6.0")
    _, report = run_units([unit_for_group(GROUP)], world.engine(MODE_DRY_RUN))
    kernel = _targets(report)["kernel"]
    assert kernel["status"] == "waiting"
    assert f"{KERNEL_IMAGE}:0.6.0 does not exist yet" in kernel["notes"]


def test_failing_command_aborts_with_nothing_pushed(world):
    world.cmd_rc["lock-it"] = 1
    rc, report = run_units([unit_for_group(GROUP)], world.engine())
    assert rc == 1
    unit = report["units"][0]
    assert unit["status"] == "error"
    assert unit["error"].startswith("command failed (exit 1): lock-it")
    assert "solver: kernel <0.6 conflicts" in unit["error"]
    assert unit["commands"] == [
        {
            "cmd": "lock-it",
            "returncode": 1,
            "output": "ran lock-it\nsolver: kernel <0.6 conflicts\n",
        }
    ]
    assert world.commits == [] and world.client.pulls == []
    # the rewrite and the command's output are put back for the next unit
    assert world.restored == [["env.lock"]]
    assert world.read("manifest.toml") == MANIFEST and world.read("env.toml") == ENV
    summary = render_summary(report)
    assert "solver: kernel <0.6 conflicts" in summary and "error" in summary


def test_no_commit_leaves_the_applied_tree_and_reports_files(world):
    rc, report = run_units([unit_for_group(GROUP)], world.engine(MODE_NO_COMMIT))
    assert rc == 0
    unit = report["units"][0]
    assert unit["files"] == ["manifest.toml", "env.toml", "env.lock"]
    assert 'app = "1.1.0"' in world.read("manifest.toml")
    assert world.commits == [] and world.client.pulls == []


def test_no_commit_failure_is_reported_and_not_restored(world):
    world.cmd_rc["check-it"] = 2
    rc, report = run_units([unit_for_group(GROUP)], world.engine(MODE_NO_COMMIT))
    assert rc == 1
    assert report["units"][0]["status"] == "error"
    assert world.restored == []  # left for inspection


def test_pin_forces_a_version_and_the_follower_reads_that_tag(world):
    eng = world.engine(MODE_DRY_RUN, pins={"application": "1.0.5"})
    _, report = run_units([unit_for_group(GROUP)], eng)
    t = _targets(report)
    assert t["app"]["to"] == "1.0.5" and t["app"]["forced"] is True
    assert t["app"]["tag"] == "v1.0.5"
    assert t["kernel"]["status"] == "not-newer"  # app 1.0.5 still names 0.5.0


def test_pin_must_exist(world):
    _, report = run_units(
        [unit_for_group(GROUP)], world.engine(MODE_DRY_RUN, pins={"app": "9.9.9"})
    )
    assert report["units"][0]["status"] == "error"
    assert "owner/app has no release or tag 9.9.9" in report["units"][0]["error"]


def test_pin_on_a_conda_source_must_be_on_the_channel(world):
    _, report = run_units(
        [unit_for_group(GROUP)], world.engine(MODE_DRY_RUN, pins={"plugin-a-ui": "2.5.0"})
    )
    assert "plugin-a 2.5.0 is not on" in report["units"][0]["error"]


def test_pin_on_a_follower_is_checked_against_the_range(world):
    _, report = run_units(
        [unit_for_group(GROUP)], world.engine(MODE_DRY_RUN, pins={"kernel": "0.7.0"})
    )
    unit = report["units"][0]
    assert unit["status"] == "error"
    assert "0.7.0 is outside app 1.1.0's own range '>=0.6.0,<0.7'" in unit["error"]


def test_only_holds_what_was_not_named(world):
    eng = world.engine(MODE_DRY_RUN, pins={"app": "1.1.0"}, only=True)
    _, report = run_units([unit_for_group(GROUP)], eng)
    t = _targets(report)
    assert t["app"]["status"] == "ok"
    assert t["kernel"]["status"] == "ok"  # a follower follows a named leader
    assert t["plugin-a"]["status"] == "not-newer"
    assert "held: not named by --pin (--only)" in t["plugin-a"]["notes"]


def test_pin_latest_means_not_forced(world):
    eng = world.engine(MODE_DRY_RUN, pins={"app": "latest"})
    _, report = run_units([unit_for_group(GROUP)], eng)
    assert _targets(report)["app"]["forced"] is False


def test_pin_latest_with_only_raises_named_target_and_holds_others(world):
    eng = world.engine(MODE_DRY_RUN, pins={"app": "latest"}, only=True)
    _, report = run_units([unit_for_group(GROUP)], eng)
    t = _targets(report)
    assert t["app"]["status"] == "ok"
    assert t["app"]["to"] == "1.1.0"
    assert t["app"]["forced"] is False
    assert t["kernel"]["status"] == "ok" and t["kernel"]["to"] == "0.6.0"
    assert t["plugin-a"]["status"] == "not-newer"
    assert "held: not named by --pin (--only)" in t["plugin-a"]["notes"]

    # Also works through a target alias on a conda target, and does not downgrade.
    eng_alias = world.engine(MODE_DRY_RUN, pins={"plugin-a-ui": "latest"}, only=True)
    _, report_alias = run_units([unit_for_group(GROUP)], eng_alias)
    ta = _targets(report_alias)
    assert ta["plugin-a"]["status"] == "ok"
    assert ta["plugin-a"]["to"] == "2.1.0"
    assert ta["plugin-a"]["forced"] is False
    assert ta["app"]["status"] == "not-newer"
    assert "held: not named by --pin (--only)" in ta["app"]["notes"]
    assert ta["kernel"]["status"] == "not-newer"

    world.client.releases["owner/app"] = "v0.9.0"
    eng_older = world.engine(MODE_DRY_RUN, pins={"app": "latest"}, only=True)
    _, report_older = run_units([unit_for_group(GROUP)], eng_older)
    assert _targets(report_older)["app"]["status"] == "not-newer"
    assert "not downgrading" in _targets(report_older)["app"]["notes"][0]


def test_forced_downgrade_is_allowed_and_noted(world):
    world.client.tags["owner/app"].append("v0.9.0")
    _upstream_app(world.client, "0.9.0", "0.5.0", ">=0.5.0,<0.6")
    world.avail.publish(CHANNEL, "app", "0.9.0")
    _, report = run_units(
        [unit_for_group(GROUP)], world.engine(MODE_DRY_RUN, pins={"app": "0.9.0"})
    )
    app = _targets(report)["app"]
    assert app["status"] == "ok" and app["to"] == "0.9.0"
    assert "downgrade from 1.0.0: named explicitly by --pin" in app["notes"]


def test_unknown_pin_name_is_a_config_error(world):
    with pytest.raises(KeyError, match="nope"):
        world.engine(pins={"nope": "1.0.0"})


def test_follows_cycle_is_an_error(world, tmp_path):
    targets = {
        "a": {"name": "a", "repo": "o/a", "file": "env.toml", "pattern": r'app = "==(.+)"',
              "follows": {"target": "b", "file": "f", "pattern": "x"}},
        "b": {"name": "b", "repo": "o/b", "file": "env.toml", "pattern": r'kernel = "==(.+)"',
              "follows": {"target": "a", "file": "f", "pattern": "x"}},
    }  # fmt: skip
    eng = ReleaseWatchEngine(targets, world.client, repo_dir=str(tmp_path), log=lambda m: None)
    _, report = run_units([unit_for_group({"name": "g", "targets": ["a", "b"]})], eng)
    assert report["units"][0]["status"] == "error"
    assert (
        "follows cycle" in report["units"][0]["error"]
        or "failed to resolve" in (report["units"][0]["error"])
    )


def test_single_target_unit_keeps_the_per_target_branch(world):
    unit = unit_for_target(TARGETS[2])
    assert unit.branch == "deputy/release-watch/plugin-a"
    _, report = run_units([unit], world.engine(MODE_DRY_RUN))
    assert report["units"][0]["kind"] == "target"
    assert report["units"][0]["title"] == "chore: bump plugin-a to 2.1.0"


def test_pattern_miss_is_an_error(world):
    (world.dir / "env.toml").write_text("nothing here\n", encoding="utf-8")
    rc, report = run_units([unit_for_group(GROUP)], world.engine(MODE_DRY_RUN))
    assert rc == 1
    assert "pattern did not match anything in env.toml" in report["units"][0]["error"]


def test_image_targets_are_refused_by_the_engine(world):
    targets = {
        "img": {"name": "img", "repo": "o/i", "image": "r/i", "containers": ["c"], "file": "x"}
    }
    eng = ReleaseWatchEngine(targets, world.client, log=lambda m: None)
    _, report = run_units([unit_for_target(targets["img"])], eng)
    assert "image targets bump alone" in report["units"][0]["error"]


# ── publish ──────────────────────────────────────────────────────────────────


def test_publish_commits_and_opens_what_a_no_commit_run_reported(world):
    _, report = run_units([unit_for_group(GROUP)], world.engine(MODE_NO_COMMIT))
    commits = []

    def commit_fn(cwd, branch, paths, message, *, base, push):
        commits.append((branch, list(paths), message, base, push))

    rc, out = publish_report(
        json.loads(json.dumps(report)), world.client, commit_fn=commit_fn, log=lambda m: None
    )
    assert rc == 0
    assert commits == [
        (
            "bump/stack",
            ["manifest.toml", "env.toml", "env.lock"],
            "fix: app 1.1.0, kernel 0.6.0, plugin-a(-ui) 2.1.0",
            "main",
            True,
        )
    ]
    assert out["mode"] == "publish"
    assert out["units"][0]["pr"]["action"] == "opened"
    assert world.client.added_labels == ["release-auto"]


def test_publish_refuses_errors_and_other_modes(world):
    world.cmd_rc["lock-it"] = 1
    _, report = run_units([unit_for_group(GROUP)], world.engine(MODE_NO_COMMIT))
    calls = []
    rc, _ = publish_report(report, world.client, commit_fn=lambda *a, **k: calls.append(a))
    assert rc == 1 and calls == [] and world.client.pulls == []
    with pytest.raises(ValueError, match="no-commit"):
        publish_report(report | {"mode": "dry-run"}, world.client)
    with pytest.raises(ValueError, match="schema"):
        publish_report({"schema": "x", "mode": "no-commit", "units": []}, world.client)


def test_publish_reports_a_failed_push(world):
    _, report = run_units([unit_for_group(GROUP)], world.engine(MODE_NO_COMMIT))

    def commit_fn(*a, **k):
        raise subprocess.CalledProcessError(1, ["git", "push"])

    rc, out = publish_report(report, world.client, commit_fn=commit_fn, log=lambda m: None)
    assert rc == 1
    assert out["units"][0]["error"].startswith("publishing failed")
