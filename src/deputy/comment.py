"""Render the sticky PR-review comment — pure, no I/O."""

from __future__ import annotations

from collections.abc import Iterable

from .labels import RELEASE_FORCE_FLAG, near_miss
from .pr_checks import PrChecks

# Hidden HTML marker used to find-and-update the single sticky comment.
# Override per-repo with the DEPUTY_MARKER env var (e.g. to keep an existing
# comment thread from a previous bot alive).
MARKER = "<!-- DEPUTY_PR_BOT -->"


def _code_list(names: Iterable[str]) -> str:
    return ", ".join(f"`{name}`" for name in names)


def render_body(checks: PrChecks, version_line: str, note: str | None = None) -> str:
    """The visible markdown body (no marker).

    ``note`` is an optional line for something deputy *did* to the PR (as
    opposed to something it checked) — currently only the removal of its own
    superseded default label. Label edits made by a bot should be readable from
    the PR, not inferred from the label list changing under you.
    """
    if checks.has_source_key:
        source_key_line = " * ✅ SOURCE_KEY secret is set"
    elif checks.secrets_withheld_from:
        source_key_line = (
            " * ℹ️ SOURCE_KEY secret not checked (GitHub does not pass Actions secrets "
            f"to {checks.secrets_withheld_from} runs)"
        )
    else:
        source_key_line = " * ℹ️ SOURCE_KEY secret not set (only needed for automated release)"
    if checks.mistyped_labels:
        meant = dict.fromkeys(
            known for label in checks.mistyped_labels for known in near_miss(label)
        )
        label_line = (
            f" * ❌ Unknown release label: {_code_list(checks.mistyped_labels)}. Did you mean "
            f"{_code_list(meant)}? Use exactly one of {_code_list(RELEASE_FORCE_FLAG)}"
        )
    elif checks.label_ok:
        label_line = " * ✅ Exactly one release label"
    else:
        label_line = " * ❌ Use exactly one release-* label (skip/auto/patch/minor/major)"
    lines = [
        " * ✅ PR title is ok"
        if checks.title_ok
        else " * ❌ PR title must start with one of: fix: feat: fix!: feat!: chore:",
        label_line,
        source_key_line,
        version_line,
    ]
    if checks.unknown_labels:
        lines.insert(
            2,
            f" * ⚠️ Not a release label deputy knows, so it decides nothing: "
            f"{_code_list(checks.unknown_labels)}",
        )
    if note:
        lines.append(f" * ℹ️ {note}")
    header = (
        "👋 I checked your PR and found no issues. Thanks!\n\n"
        if checks.ok
        else "👋 I checked your PR and found some things to address:\n\n"
    )
    return "# PR Review\n\n" + header + "\n".join(lines) + "\n"


def render_sticky(checks: PrChecks, version_line: str, note: str | None = None) -> str:
    """The body actually posted: marker + visible body."""
    return MARKER + "\n" + render_body(checks, version_line, note)
