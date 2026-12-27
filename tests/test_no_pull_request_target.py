"""deputy without `pull_request_target`.

GitHub blocks `pull_request_target` on public repositories by default, so the
workflow templates moved:

* pr-review runs on `pull_request`, where a fork PR's token is read-only: the
  checks still decide pass/fail, and the review goes to the job summary.
* tag-on-merge runs on `push` to main and finds the merged PR from the pushed
  commit. Its own release commit also pushes to main, so it must recognise that
  and do nothing (the release-loop guard).
"""

import json

import pytest

from deputy import cli
from deputy.actions_io import (
    append_step_summary,
    is_fork_pull_request,
    is_push_event,
    parse_pull_request,
    parse_push,
    secrets_withheld_from,
)
from deputy.comment import MARKER
from deputy.flows import is_release_commit, merged_pr_for_push, pr_review, tag_on_merge
from deputy.github import GitHubError, RestGitHubClient
from deputy.packages import Package
from fakes import FakeGitHubClient, OutputRecorder, api_pr, pr_event, push_event

SHA = "a" * 40


def _tag(event, client, **kwargs):
    calls = []
    sleeps = []
    rc = tag_on_merge(
        event,
        client=client,
        release_fn=lambda flag: (calls.append(flag), 0)[1],
        sleep_fn=sleeps.append,
        **kwargs,
    )
    return rc, calls, sleeps


# ── tag-on-merge: commit -> PR lookup ─────────────────────────────────────────


def test_push_of_a_merge_releases_per_the_merged_prs_label():
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [api_pr(labels=["release-minor"], merge_commit_sha=SHA)]
    rc, calls, _ = _tag(push_event(sha=SHA), client)
    assert rc == 0
    assert calls == ["--minor"]
    assert client.commit_pull_lookups == [SHA]


def test_lookup_picks_the_pr_whose_merge_commit_is_the_pushed_sha():
    # An open PR whose branch contains the commit, and a merged PR that landed
    # as some other commit, are both listed for the sha. Neither produced it.
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [
        api_pr(number=1, labels=["release-major"], merge_commit_sha="c" * 40, merged=False),
        api_pr(number=2, labels=["release-major"], merge_commit_sha="d" * 40),
        api_pr(number=3, labels=["release-patch"], merge_commit_sha=SHA),
    ]
    pr = merged_pr_for_push(push_event(sha=SHA), client, sleep_fn=lambda s: None)
    assert pr is not None
    assert pr.number == 3
    assert pr.labels == ["release-patch"]
    assert pr.merged
    assert pr.merge_commit_sha == SHA


def test_an_unmerged_pr_with_a_matching_sha_is_not_taken():
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [api_pr(merge_commit_sha=SHA, merged=False)]
    assert merged_pr_for_push(push_event(sha=SHA), client, sleep_fn=lambda s: None) is None


def test_the_label_defaults_apply_to_a_pushed_merge_too():
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [api_pr(labels=[], merge_commit_sha=SHA)]
    rc, calls, _ = _tag(push_event(sha=SHA), client, default_label="release-patch")
    assert rc == 0
    assert calls == ["--patch"]


def test_a_pushed_merge_labelled_skip_releases_nothing():
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [api_pr(labels=["release-skip"], merge_commit_sha=SHA)]
    rc, calls, _ = _tag(push_event(sha=SHA), client)
    assert rc == 0
    assert calls == []


def test_a_pushed_merge_releases_the_packages_its_merge_commit_touched():
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [
        api_pr(number=9, title="fix: x", labels=["release-auto"], merge_commit_sha=SHA)
    ]
    seen_shas = []
    released = []
    rc = tag_on_merge(
        push_event(sha=SHA),
        client=client,
        packages=[Package("app", "app", overrides={}, changelog_file="app/CHANGELOG.md")],
        changed_files_fn=lambda sha: seen_shas.append(sha) or ["app/x.py"],
        package_release_fn=lambda package, flag, pr: (
            released.append((package.name, flag, pr.number)) or 0
        ),
        sleep_fn=lambda s: None,
    )
    assert rc == 0
    assert seen_shas == [SHA]
    assert released == [("app", "--patch", 9)]


def test_push_without_a_client_is_a_wiring_error():
    with pytest.raises(ValueError):
        tag_on_merge(push_event(), release_fn=lambda flag: 0)


# ── tag-on-merge: nothing to release ──────────────────────────────────────────


def test_a_push_with_no_merged_pr_exits_zero_and_releases_nothing(capsys):
    client = FakeGitHubClient()  # a direct push / bot commit: no PR at all
    rc, calls, _ = _tag(push_event(sha=SHA, message="chore: bundle"), client)
    assert rc == 0
    assert calls == []
    assert "No merged pull request is associated with" in capsys.readouterr().out


def test_the_no_pr_lookup_retries_before_giving_up():
    client = FakeGitHubClient()
    rc, _, sleeps = _tag(push_event(sha=SHA), client)
    assert rc == 0
    assert client.commit_pull_lookups == [SHA, SHA, SHA]
    assert len(sleeps) == 2  # between attempts, not after the last


def test_a_lagging_association_is_found_on_a_retry():
    client = FakeGitHubClient()
    answers = [[], [api_pr(labels=["release-minor"], merge_commit_sha=SHA)]]

    def lagging(sha):
        client.commit_pull_lookups.append(sha)
        return answers.pop(0)

    client.list_commit_pulls = lagging  # type: ignore[method-assign]
    rc, calls, sleeps = _tag(push_event(sha=SHA), client)
    assert rc == 0
    assert calls == ["--minor"]
    assert len(sleeps) == 1


def test_a_branch_deletion_releases_nothing():
    event = push_event(sha="0" * 40)
    event["deleted"] = True
    client = FakeGitHubClient()
    rc, calls, _ = _tag(event, client)
    assert rc == 0
    assert calls == []
    assert client.commit_pull_lookups == []


# ── tag-on-merge: the release-loop guard ──────────────────────────────────────


def test_the_release_commit_is_skipped_without_an_api_call(capsys):
    # semantic-release's version commit, pushed with the deploy key, starts this
    # same workflow again. It must not release a second time.
    client = FakeGitHubClient()
    # Even if GitHub somehow associated a releasing PR with it, the author wins.
    client.commit_pulls[SHA] = [api_pr(labels=["release-minor"], merge_commit_sha=SHA)]
    event = push_event(
        sha=SHA,
        author="semantic-release",
        email="semantic-release@users.noreply.github.com",
        message="0.12.0\n\nAutomatically generated by python-semantic-release",
    )
    rc, calls, _ = _tag(event, client)
    assert rc == 0
    assert calls == []
    assert client.commit_pull_lookups == []
    assert "release-loop guard" in capsys.readouterr().out


def test_semantic_releases_default_author_is_recognised():
    # Without a git identity configured, semantic-release commits as its own
    # default `semantic-release <semantic-release>`.
    assert is_release_commit("semantic-release", "semantic-release")
    assert is_release_commit("", "semantic-release@users.noreply.github.com")
    assert is_release_commit("Semantic-Release", "")
    assert not is_release_commit("Some Dev", "dev@example.com")
    assert not is_release_commit("semantic-release-fan", "fan@example.com")


def test_an_unrecognised_release_commit_still_releases_nothing():
    # The second guard: a release commit is a direct push, so it has no merged
    # PR whose merge commit it is -- whoever it was authored as.
    client = FakeGitHubClient()
    client.commit_pulls[SHA] = [api_pr(labels=["release-minor"], merge_commit_sha="e" * 40)]
    rc, calls, _ = _tag(push_event(sha=SHA, author="release-bot", message="0.12.0"), client)
    assert rc == 0
    assert calls == []


# ── tag-on-merge: older pins' pull_request_target payload still works ─────────


def test_a_legacy_closed_event_still_releases_without_a_client():
    calls = []
    rc = tag_on_merge(
        pr_event(merged=True, labels=["release-patch"]),
        release_fn=lambda flag: (calls.append(flag), 0)[1],
    )
    assert rc == 0
    assert calls == ["--patch"]


# ── payload parsing ───────────────────────────────────────────────────────────


def test_push_and_pull_request_payloads_are_told_apart():
    assert is_push_event(push_event())
    assert not is_push_event(pr_event())
    assert not is_push_event({})


def test_parse_push_reads_the_head_commit():
    push = parse_push(push_event(sha=SHA, author="A", email="a@example.com", message="m"))
    assert (push.sha, push.ref, push.author_name, push.author_email, push.message) == (
        SHA,
        "refs/heads/main",
        "A",
        "a@example.com",
        "m",
    )


def test_a_rest_pr_object_counts_as_merged_by_merged_at():
    assert parse_pull_request({"pull_request": api_pr()}).merged
    assert not parse_pull_request({"pull_request": api_pr(merged=False)}).merged


def _fork_event(**kwargs):
    event = pr_event(**kwargs)
    event["pull_request"]["head"] = {"repo": {"full_name": "someone/r"}}
    event["pull_request"]["base"]["repo"] = {"full_name": "o/r"}
    return event


def test_a_fork_pr_is_recognised():
    assert is_fork_pull_request(_fork_event())
    same = _fork_event()
    same["pull_request"]["head"]["repo"]["full_name"] = "O/R"
    assert not is_fork_pull_request(same)
    assert not is_fork_pull_request(pr_event())  # no repo info: not claimed


def test_secrets_are_withheld_from_dependabot_and_fork_runs():
    def withheld(event, event_name="pull_request", actor="someone"):
        return secrets_withheld_from(event, event_name=event_name, actor=actor)

    assert withheld(pr_event(), actor="dependabot[bot]") == "Dependabot"
    assert withheld(_fork_event()) == "fork PR"
    assert withheld(pr_event()) == ""
    # pull_request_target runs get the secrets, so there a missing key is missing.
    assert withheld(pr_event(), "pull_request_target", "dependabot[bot]") == ""
    assert withheld(_fork_event(), "pull_request_target") == ""


def test_the_cli_reports_a_dependabot_run_as_not_checked(monkeypatch, tmp_path):
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(pr_event(title="chore: bump")), encoding="utf-8")
    for name, value in {
        "GITHUB_TOKEN": "t",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_ACTOR": "dependabot[bot]",
        "HAS_SOURCE_KEY": "false",
    }.items():
        monkeypatch.setenv(name, value)
    client = FakeGitHubClient()
    client.labels[7] = ["release-skip"]
    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a: client)
    monkeypatch.setattr(
        cli,
        "pr_review",
        lambda *a, **kw: pr_review(
            *a,
            **kw,
            version_line_fn=lambda d: " * v",
            seed_fn=lambda t: None,
            set_output_fn=OutputRecorder(),
        ),
    )
    assert cli.main(["pr-review"]) == 0
    assert "SOURCE_KEY secret not checked" in client.comments[0].body


def test_append_step_summary(tmp_path):
    path = tmp_path / "summary.md"
    append_step_summary("one", str(path))
    append_step_summary("two\n", str(path))
    assert path.read_text(encoding="utf-8") == "one\ntwo\n"


def test_append_step_summary_outside_actions_is_a_no_op(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    append_step_summary("nothing happens")


# ── pr-review on a fork PR: read-only token ───────────────────────────────────


def _review_read_only(event, labels):
    client = FakeGitHubClient()
    client.read_only = True
    client.labels[event["pull_request"]["number"]] = labels
    out = OutputRecorder()
    summary = []
    rc = pr_review(
        event,
        client,
        has_source_key=False,
        version_line_fn=lambda decision: " * (version line)",
        seed_fn=lambda title: None,
        set_output_fn=out,
        summary_fn=summary.append,
    )
    return rc, client, out, summary


def test_a_fork_pr_passing_the_checks_passes_without_writing(capsys):
    rc, client, out, summary = _review_read_only(
        _fork_event(title="feat: x", labels=["release-minor"]), ["release-minor"]
    )
    assert rc == 0
    assert out.values["review_ok"] == "true"
    assert client.comments == []
    assert client.refused_writes == 1  # the first refusal stops further attempts
    assert len(summary) == 1
    assert "PR #7" in summary[0]
    assert MARKER not in summary[0]
    assert "fork PR" in capsys.readouterr().out


def test_a_fork_pr_failing_the_checks_still_fails():
    rc, _client, out, summary = _review_read_only(
        _fork_event(title="not conventional", labels=["release-minor"]), ["release-minor"]
    )
    assert rc == 1
    assert out.values["review_ok"] == "false"
    assert "things to address" in summary[0]


def test_a_labelless_fork_pr_is_judged_on_the_default_it_could_not_apply():
    rc, client, _out, _ = _review_read_only(_fork_event(title="feat: x", labels=[]), [])
    assert rc == 0
    assert client.added_labels == []


def test_a_fork_pr_with_a_stale_default_says_it_could_not_remove_it():
    rc, client, _, summary = _review_read_only(
        _fork_event(title="feat: x", labels=["release-auto", "release-patch"]),
        ["release-auto", "release-patch"],
    )
    assert rc == 0
    assert client.removed_labels == []
    assert "could not remove it" in summary[0]


def test_read_only_without_fork_info_still_degrades(capsys):
    # A Dependabot PR's token is read-only too, and its payload names no fork.
    rc, _, _, summary = _review_read_only(
        pr_event(title="chore: bump", labels=["release-skip"]), ["release-skip"]
    )
    assert rc == 0
    assert summary
    assert "the token is read-only" in capsys.readouterr().out


def test_a_same_repo_pr_writes_no_summary():
    client = FakeGitHubClient()
    client.labels[7] = ["release-minor"]
    summary = []
    pr_review(
        pr_event(title="feat: x", labels=["release-minor"]),
        client,
        has_source_key=True,
        version_line_fn=lambda d: "v",
        seed_fn=lambda t: None,
        set_output_fn=OutputRecorder(),
        summary_fn=summary.append,
    )
    assert len(client.comments) == 1
    assert summary == []


def test_other_api_errors_are_not_mistaken_for_read_only():
    client = FakeGitHubClient()

    def boom(name, color):
        raise GitHubError("POST .../labels failed: HTTP 500", status=500)

    client.ensure_label = boom  # type: ignore[method-assign]
    with pytest.raises(GitHubError):
        pr_review(
            pr_event(title="feat: x", labels=["release-minor"]),
            client,
            has_source_key=True,
            version_line_fn=lambda d: "v",
            seed_fn=lambda t: None,
            set_output_fn=OutputRecorder(),
            summary_fn=lambda s: None,
        )


# ── REST adapter ──────────────────────────────────────────────────────────────


def test_list_commit_pulls_asks_the_commit_endpoint():
    client = RestGitHubClient("tok", "owner/repo")
    calls = []

    def fake_request(method, path, body=None, repo=None):
        calls.append((method, path))
        return [api_pr(merge_commit_sha=SHA)] if len(calls) == 1 else []

    client._request = fake_request  # type: ignore[method-assign]
    pulls = client.list_commit_pulls(SHA)
    url = f"/commits/{SHA}/pulls?per_page=100&limit=100&page="
    assert calls == [("GET", f"{url}1"), ("GET", f"{url}2")]
    assert pulls[0]["merge_commit_sha"] == SHA
