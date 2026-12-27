"""``release-*`` labels deputy does not know: a near miss of a known one fails the review,
any other is only pointed out."""

from __future__ import annotations

import pytest

from deputy.flows import pr_review, tag_on_merge
from deputy.labels import RELEASE_FORCE_FLAG, decide_bump, near_miss
from fakes import FakeGitHubClient, OutputRecorder, pr_event


@pytest.mark.parametrize(
    ("word", "meant"),
    [
        ("skipp", "skip"),
        ("skp", "skip"),
        ("skips", "skip"),
        ("atuo", "auto"),
        ("pacth", "patch"),
        ("path", "patch"),
        ("Patch", "patch"),
        ("PACTH", "patch"),
        ("mino", "minor"),
        ("minot", "minor"),
        ("majr", "major"),
        ("-major", "major"),
    ],
)
def test_a_near_miss_names_the_label_it_is_close_to(word, meant):
    assert near_miss(f"release-{word}") == (f"release-{meant}",)


def test_a_near_miss_of_two_labels_names_both():
    assert near_miss("release-manor") == ("release-minor", "release-major")


@pytest.mark.parametrize(
    "label",
    [
        *RELEASE_FORCE_FLAG,
        "release-notes",
        "release-blocker",
        "release-candidate",
        "release-train",
        "release-manager",
        "release-branch",
        "release-ship",
        "release-stop",
        "release-major-changes",
        "release-auth",
        "release-batch",
        "release-watch",
        "release-automation",
        "release-x",
        "release-",
        "skipp",
        "bug",
    ],
)
def test_known_labels_and_ordinary_words_are_no_near_miss(label):
    assert near_miss(label) == ()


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


def _lines(client, text):
    return [x for x in client.comments[0].body.splitlines() if text in x]


def test_the_comment_says_which_label_a_near_miss_is_probably_meant_to_be():
    _, _, client = _review(["release-skipp"])
    (line,) = _lines(client, "Unknown release label")
    assert "Did you mean `release-skip`?" in line


@pytest.mark.parametrize(
    ("labels", "default", "after", "removed"),
    [
        (["release-notes"], "release-auto", ["release-notes", "release-auto"], []),
        (["release-notes"], "release-skip", ["release-notes", "release-skip"], []),
        (["release-notes", "release-minor"], "release-auto", None, []),
        (
            ["release-auto", "release-notes", "release-minor"],
            "release-auto",
            ["release-notes", "release-minor"],
            ["release-auto"],
        ),
    ],
)
def test_another_release_label_passes_with_a_warning(labels, default, after, removed):
    rc, ok, client = _review(labels, default_label=default)
    assert (rc, ok) == (0, "true")
    assert client.labels[7] == (after or labels)
    assert client.removed_labels == removed
    assert _lines(client, "Exactly one release label")
    (warning,) = _lines(client, "⚠️")
    assert "`release-notes`" in warning and "decides nothing" in warning


def test_a_near_miss_beside_another_release_label_fails_and_both_are_named():
    rc, ok, client = _review(["release-notes", "release-skipp"])
    assert (rc, ok) == (1, "false")
    assert client.added_labels == client.removed_labels == []
    (error,) = _lines(client, "❌")
    (warning,) = _lines(client, "⚠️")
    assert "release-skipp" in error and "release-notes" not in error
    assert "release-notes" in warning and "release-skipp" not in warning


def test_two_explicit_labels_still_fail_beside_another_release_label():
    rc, _, client = _review(["release-patch", "release-minor", "release-notes"])
    assert rc == 1
    assert _lines(client, "❌ Use exactly one release-* label")
    assert _lines(client, "⚠️")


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


@pytest.mark.parametrize(
    ("labels", "calls"),
    [(["release-notes"], [""]), (["release-notes", "release-minor"], ["--minor"])],
)
def test_a_merge_with_another_release_label_only_logs_it(labels, calls, capsys):
    rc, got_calls, summary = _merge(labels)
    assert (rc, got_calls, summary) == (3, calls, [])
    out = capsys.readouterr().out
    assert "::" not in out
    assert "release-notes" in out


def test_a_merge_with_both_kinds_warns_about_the_near_miss_only(capsys):
    _, calls, summary = _merge(["release-notes", "release-skipp"])
    assert (calls, len(summary)) == ([""], 1)
    (warning,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("::")]
    assert "release-skipp" in warning and "release-notes" not in warning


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
