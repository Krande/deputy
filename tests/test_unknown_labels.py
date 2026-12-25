"""A ``release-*`` label deputy does not know fails the review; a merge only warns."""

from __future__ import annotations

import pytest

from deputy.flows import pr_review, tag_on_merge
from deputy.labels import RELEASE_FORCE_FLAG, decide_bump
from fakes import FakeGitHubClient, OutputRecorder, pr_event


def _review(labels, **kwargs):
    client, out = FakeGitHubClient(), OutputRecorder()
    client.labels[7] = list(labels)
    rc = pr_review(
        pr_event(title="feat: x", labels=labels),
        client,
        has_source_key=True,
        version_line_fn=lambda decision: "v",
        seed_fn=lambda title: None,
        set_output_fn=out,
        **kwargs,
    )
    return rc, out.values["review_ok"], client


@pytest.mark.parametrize(
    "labels",
    [
        ["release-skipp"],
        ["release-skipp", "release-patch"],
        ["release-auto", "release-skipp"],
        ["release-patch", "release-minor", "release-skipp"],
    ],
)
def test_the_review_fails_and_names_the_label_and_the_valid_ones(labels):
    rc, ok, client = _review(labels)
    assert (rc, ok) == (1, "false")
    (line,) = [x for x in client.comments[0].body.splitlines() if "release label" in x]
    assert line.startswith(" * ❌ Unknown release label: `release-skipp`.")
    for name in RELEASE_FORCE_FLAG:
        assert f"`{name}`" in line
    # Neither removed, nor papered over with the default.
    assert client.removed_labels == client.added_labels == []


def test_the_superseded_default_still_goes_but_the_unknown_label_stays():
    rc, _, client = _review(["release-auto", "release-patch", "release-skipp"])
    assert rc == 1
    assert client.removed_labels == ["release-auto"]
    assert client.labels[7] == ["release-patch", "release-skipp"]


def test_other_labels_are_not_deputys_business():
    rc, _, client = _review(["bug", "released", "release-patch"])
    assert rc == 0
    assert "Exactly one release label" in client.comments[0].body


def _merge(labels, **kwargs):
    calls, summary = [], []
    rc = tag_on_merge(
        pr_event(title="feat: x", labels=labels, merged=True),
        release_fn=lambda flag: (calls.append(flag), 3)[1],
        summary_fn=summary.append,
        **kwargs,
    )
    return rc, calls, summary


@pytest.mark.parametrize(
    ("labels", "default", "rc", "calls", "counts_as"),
    [
        (["release-skipp"], "release-auto", 3, [""], "; it counts as release-auto."),
        (["release-skipp"], "release-skip", 0, [], "; it counts as release-skip."),
        (["release-skipp", "release-minor"], "release-auto", 3, ["--minor"], "release-minor."),
    ],
)
def test_a_merge_releases_as_before_and_warns(labels, default, rc, calls, counts_as, capsys):
    got_rc, got_calls, summary = _merge(labels, default_label=default)
    assert (got_rc, got_calls) == (rc, calls)
    (warning,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("::")]
    assert warning.startswith("::warning::PR #7 merged with a release label")
    assert "release-skipp" in warning and warning.endswith(counts_as)
    assert len(summary) == 1


def test_two_explicit_labels_and_an_unknown_one_give_both_warnings(capsys):
    rc, calls, summary = _merge(["release-patch", "release-minor", "release-skipp"])
    assert (rc, calls, len(summary)) == (0, [], 2)
    out = capsys.readouterr().out
    assert "ignored: release-skipp." in out
    assert "(release-patch, release-minor)" in out


def test_the_decision_itself_is_unchanged():
    plain, typo = decide_bump(["release-patch"]), decide_bump(["release-patch", "release-x"])
    assert (typo.release, typo.flag, typo.label) == (plain.release, plain.flag, plain.label)
    assert (plain.unknown, typo.unknown) == ((), ("release-x",))
