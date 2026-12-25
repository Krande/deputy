"""Release-label rules — pure, no I/O."""

from __future__ import annotations

from dataclasses import dataclass

# Each release-* label maps to a semantic-release force flag:
#   None -> do not release at all (release-skip)
#   ""   -> release, but let semantic-release derive the bump from commit history
#   "--patch"/"--minor"/"--major" -> force that bump level
RELEASE_FORCE_FLAG: dict[str, str | None] = {
    "release-skip": None,
    "release-auto": "",
    "release-patch": "--patch",
    "release-minor": "--minor",
    "release-major": "--major",
}

#: Labels starting like this are deputy's. One it does not know is a mistake
#: (``release-skipp``), never a label of the repository's own.
RESERVED_PREFIX = "release-"

# Label name -> hex colour. Used to (re)create the label palette on the repo.
LABEL_PALETTE: dict[str, str] = {
    "release-skip": "b3b3b3",
    "release-auto": "ffff00",
    "release-patch": "00ff00",
    "release-minor": "0000ff",
    "release-major": "ff0000",
    "silence-bot": "000000",
}

SILENCE_LABEL = "silence-bot"
# Built-in fallback when a repo configures nothing. Overridable per-repo via
# deputy.toml's [pr_review].default_label (see config.resolve_default_label).
#
# "release-auto", not "release-skip": forgetting the label is far more common
# than wanting a merge to release nothing, and the two mistakes are not
# symmetric. A forgotten label under a skip default is silent -- the PR merges,
# no tag is cut, and the omission surfaces later as "why is the fix not in any
# release?". Under an auto default the same forgotten label releases at the
# level the commit history implies, which is what a conventional-commit repo
# already encodes. Not releasing stays available and explicit: label the PR
# release-skip.
DEFAULT_LABEL = "release-auto"


@dataclass(frozen=True)
class BumpDecision:
    """Outcome of interpreting a PR's release-* labels."""

    release: bool  # should a tag/release be produced?
    flag: str | None  # semantic-release force flag ("" | --patch | ...), None if no release
    label: str  # the single effective label (or "release-skip")
    present: tuple[str, ...]  # recognised release-* labels found on the PR
    multiple: bool  # more than one release-* label present (invalid)
    # The default label that lost to an explicit one and should come off the PR
    # (see `decide_bump`). None whenever nothing was superseded.
    superseded_default: str | None = None
    # Labels that start with "release-" but are none of the known ones. They decide
    # nothing; the review fails on them and tag-on-merge warns.
    unknown: tuple[str, ...] = ()

    @property
    def reason(self) -> str:
        if self.multiple:
            return "multiple release-* labels"
        return self.label


def decide_bump(labels: list[str], default_label: str = DEFAULT_LABEL) -> BumpDecision:
    """Interpret a PR's labels into a release decision.

    A missing release label falls back to ``default_label`` — the repo's
    configured default (``[pr_review].default_label``), which the review flow
    also applies to the PR — defaulting to ``release-auto``. More than one
    release-* label is invalid.

    Whether to release is decided by the label's *flag*, not by comparing the
    label to the default: ``None`` means "do not release", every other flag
    means "release". A PR explicitly labelled ``release-skip`` therefore never
    releases, even under a ``release-auto`` default.

    **The default is a fallback, so it yields to an explicit choice.** When the
    default label sits next to exactly one other release-* label, that other
    label decides and the default is reported in ``superseded_default`` for the
    review flow to take off the PR. Without this rule, the ordinary sequence
    "PR has no label -> deputy applies the default -> author adds the label they
    actually wanted" leaves two labels behind, and two labels release *nothing*:
    the PR merges green and no version is ever cut. That silence is the whole
    reason the rule exists.

    Two *explicit* labels are still a hard error — resolving ``release-patch``
    against ``release-minor`` would be a guess, and a wrong guess ships the wrong
    version. Only the repo's own default is ever dropped, and only when a single
    explicit label is there to replace it.

    An unknown ``release-*`` label takes no part in the decision, it is only reported
    in ``unknown``.

    Caveat, stated plainly: a label set carries no author, so a PR labelled with
    the default *by hand* is indistinguishable from one deputy defaulted, and
    this rule will drop it too. That is the intended trade — the label deputy
    applies unprompted is far more common than a deliberate duplicate — but it is
    a resolution, not a proof.
    """
    present = tuple(label for label in labels if label in RELEASE_FORCE_FLAG)
    unknown = tuple(
        label
        for label in labels
        if label.startswith(RESERVED_PREFIX) and label not in RELEASE_FORCE_FLAG
    )
    if not present:
        present = (default_label,)

    superseded: str | None = None
    effective = present
    if len(present) == 2 and default_label in present:
        superseded = default_label
        effective = tuple(label for label in present if label != default_label)

    if len(effective) > 1:
        return BumpDecision(False, None, effective[0], present, True, unknown=unknown)
    label = effective[0]
    flag = RELEASE_FORCE_FLAG[label]
    return BumpDecision(flag is not None, flag, label, present, False, superseded, unknown)
