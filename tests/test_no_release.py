"""tag-on-merge says why a green run cut no release.

The cases that depend on git or on semantic-release's own decision run the real
tools in a temporary repository with a bare ``origin`` beside it.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from deputy.actions_io import annotate, escape_command_data
from deputy.config import write_release_config
from deputy.flows import pr_review, tag_on_merge
from deputy.github import GitHubError
from deputy.version import run_release
from fakes import FakeGitHubClient, OutputRecorder, api_pr, pr_event, push_event
from release_repo import commit, git, make_release_repo


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return make_release_repo(tmp_path, monkeypatch)


def _semantic_release(config_file):
    """The real run, minus the GitHub Release (there is no GitHub here)."""

    def runner(cmd):
        cmd = [c for c in cmd if c != "--vcs-release"]
        assert cmd.pop(0) == "semantic-release"
        return subprocess.run([sys.executable, "-m", "semantic_release", *cmd, "--no-vcs-release"])

    return lambda flag: run_release(config_file, flag, runner)


def _merge(sha, title, label, *, release_fn=None, overrides=None, config_file=None):
    config_file = config_file or write_release_config(overrides)
    summary: list[str] = []
    rc = tag_on_merge(
        pr_event(title=title, labels=[label], merged=True, merge_commit_sha=sha),
        config_file=config_file,
        release_fn=release_fn or _semantic_release(config_file),
        summary_fn=summary.append,
    )
    return rc, summary


def _warnings(capsys) -> list[str]:
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("::")]


# ── semantic-release exits 0 without releasing ────────────────────────────────


def test_a_releasable_title_over_an_unreleasable_commit_warns(repo, capsys):
    sha = commit(repo, "Tidy up 100% (#7)")
    rc, summary = _merge(sha, "fix: handle empty input", "release-auto")
    assert rc == 0
    assert git(repo, "tag") == "v1.0.0"
    (warning,) = _warnings(capsys)
    assert warning.startswith("::warning::No release for PR #7: the PR title")
    assert "asks for a patch release" in warning
    assert "'Tidy up 100%25 (#7)'" in warning
    assert len(summary) == 1
    assert summary[0].startswith("**Warning:** No release for PR #7")


def test_a_release_warns_about_nothing(repo, capsys):
    sha = commit(repo, "fix: handle empty input (#7)")
    rc, summary = _merge(sha, "fix: handle empty input", "release-auto")
    assert rc == 0
    assert git(repo, "tag").split() == ["v1.0.0", "v1.0.1"]
    assert _warnings(capsys) == []
    assert summary == []


def test_a_title_that_asks_for_no_release_is_normal(repo, capsys):
    sha = commit(repo, "chore: tidy (#7)")
    rc, summary = _merge(sha, "chore: tidy", "release-auto")
    assert rc == 0
    assert _warnings(capsys) == []
    assert summary == []


def test_a_queued_run_whose_commit_is_already_released_is_normal(repo, capsys):
    first = commit(repo, "fix: one (#7)")
    second = commit(repo, "fix: two (#8)")
    # The first run starts from the tip, so it releases both commits.
    assert _merge(first, "fix: one", "release-auto") == (0, [])
    assert git(repo, "tag").split() == ["v1.0.0", "v1.0.1"]
    assert _merge(second, "fix: two", "release-auto") == (0, [])
    assert git(repo, "tag").split() == ["v1.0.0", "v1.0.1"]
    assert _warnings(capsys) == []


def test_a_tag_that_is_no_release_does_not_count_as_one(repo, capsys):
    sha = commit(repo, "Tidy up (#7)")
    git(repo, "tag", "nightly")
    rc, _ = _merge(sha, "fix: handle empty input", "release-auto")
    assert rc == 0
    assert len(_warnings(capsys)) == 1


@pytest.mark.parametrize("label", ["release-auto", "release-minor"])
def test_a_branch_outside_release_branches_warns(repo, capsys, label):
    git(repo, "checkout", "-q", "-b", "develop")
    sha = commit(repo, "fix: handle empty input (#7)")
    rc, summary = _merge(sha, "fix: handle empty input", label)
    assert rc == 0
    assert git(repo, "tag") == "v1.0.0"
    (warning,) = _warnings(capsys)
    assert "branch 'develop' is not a release branch" in warning
    assert "(main|master)" in warning
    assert len(summary) == 1


def test_a_configured_release_branch_releases_without_a_warning(repo, capsys):
    git(repo, "checkout", "-q", "-b", "develop")
    sha = commit(repo, "fix: handle empty input (#7)")
    overrides = {"branches": {"dev": {"match": "develop"}}}
    rc, _ = _merge(sha, "fix: handle empty input", "release-auto", overrides=overrides)
    assert rc == 0
    assert "v1.0.1" in git(repo, "tag").split()
    assert _warnings(capsys) == []


def test_a_forced_level_without_a_tag_warns(repo, capsys):
    sha = commit(repo, "chore: tidy (#7)")
    rc, _ = _merge(sha, "chore: tidy", "release-minor", release_fn=lambda flag: 0)
    assert rc == 0
    (warning,) = _warnings(capsys)
    assert "told to cut a minor release" in warning


def test_a_failed_release_keeps_its_exit_code_and_adds_nothing(repo, capsys):
    sha = commit(repo, "fix: handle empty input (#7)")
    rc, summary = _merge(sha, "fix: x", "release-auto", release_fn=lambda flag: 3)
    assert rc == 3
    assert _warnings(capsys) == []
    assert summary == []


# ── the check itself fails ────────────────────────────────────────────────────


def _released(calls):
    return lambda flag: (calls.append(flag), 0)[1]


def test_outside_a_repository_the_release_result_stands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    calls = []
    rc, summary = _merge("", "fix: x", "release-auto", release_fn=_released(calls))
    assert (rc, calls, summary) == (0, [""], [])
    out = capsys.readouterr().out
    assert "could not check whether a release was made" in out
    assert "not a git repository" in out


def test_without_git_the_release_result_stands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    calls = []
    rc, summary = _merge("", "fix: x", "release-minor", release_fn=_released(calls))
    assert (rc, calls, summary) == (0, ["--minor"], [])
    assert "could not check whether a release was made" in capsys.readouterr().out


def test_an_unknown_commit_or_config_leaves_the_result_alone(repo, capsys):
    release_fn = _released([])
    assert _merge("f" * 40, "fix: x", "release-auto", release_fn=release_fn) == (0, [])
    missing = str(repo / "missing.toml")
    assert _merge("", "fix: x", "release-auto", release_fn=release_fn, config_file=missing) == (
        0,
        [],
    )
    assert capsys.readouterr().out.count("could not check whether a release was made") == 2


def test_an_unwritable_summary_is_ignored(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "missing" / "summary.md"))
    assert tag_on_merge({}) == 0
    assert len(_warnings(capsys)) == 1


# ── nothing to release in the first place ─────────────────────────────────────


@pytest.mark.parametrize("event", [{}, {"inputs": {}, "ref": "refs/heads/main"}])
def test_an_event_without_a_pull_request_says_so(event, capsys):
    calls, summary = [], []
    assert tag_on_merge(event, release_fn=_released(calls), summary_fn=summary.append) == 0
    assert calls == []
    out = capsys.readouterr().out
    assert out.startswith("::warning::The event carries no pull request")
    assert "not merged" not in out
    assert len(summary) == 1


def test_an_unmerged_pr_is_still_reported_as_that(capsys):
    assert tag_on_merge(pr_event(merged=False)) == 0
    assert capsys.readouterr().out == "PR is not merged; nothing to do.\n"


def test_a_push_without_a_merged_pr_is_a_notice(capsys):
    summary = []
    rc = tag_on_merge(
        push_event(), client=FakeGitHubClient(), sleep_fn=lambda s: None, summary_fn=summary.append
    )
    assert rc == 0
    (line,) = _warnings(capsys)
    assert line.startswith("::notice::No merged pull request is associated with")
    assert len(summary) == 1


def test_the_release_commit_gets_no_annotation(capsys):
    summary = []
    rc = tag_on_merge(
        push_event(author="semantic-release"),
        client=FakeGitHubClient(),
        summary_fn=summary.append,
    )
    assert rc == 0
    assert _warnings(capsys) == []
    assert summary == []


@pytest.mark.parametrize("extra", [[], ["release-auto"]])
def test_two_explicit_labels_are_named(extra, capsys):
    client = FakeGitHubClient()
    client.commit_pulls["a" * 40] = [api_pr(labels=["release-patch", "release-minor", *extra])]
    calls, summary = [], []
    rc = tag_on_merge(
        push_event(), client=client, release_fn=_released(calls), summary_fn=summary.append
    )
    assert (rc, calls) == (0, [])
    (warning,) = _warnings(capsys)
    assert "(release-patch, release-minor)" in warning
    assert len(summary) == 1


# ── pr-review and the annotation format ───────────────────────────────────────


def test_pr_review_says_when_it_falls_back_to_the_payload_labels(capsys):
    client = FakeGitHubClient()

    def boom(issue):
        raise GitHubError('GET .../labels failed: HTTP 502 -- {\n  "message": "x"\n}', status=502)

    client.list_labels = boom  # type: ignore[method-assign]
    rc = pr_review(
        pr_event(title="feat: x", labels=["release-minor"]),
        client,
        has_source_key=True,
        version_line_fn=lambda d: "v",
        seed_fn=lambda t: None,
        set_output_fn=OutputRecorder(),
    )
    assert rc == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "could not read the PR's live labels" in line
    assert "HTTP 502" in line


def test_annotations_are_escaped_and_the_summary_stays_one_line(capsys):
    assert escape_command_data("50%\r\nnext") == "50%25%0D%0Anext"
    summary = []
    annotate("warning", "50%\nnext", summary_fn=summary.append)
    assert capsys.readouterr().out == "::warning::50%25%0Anext\n"
    assert summary == ["**Warning:** 50% next\n"]
