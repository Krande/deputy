"""Thin adapter over the GitHub Actions runtime: event payload + step outputs.

The Actions "machinery" is just env vars + a JSON event file + an output file, so
everything here is trivially fakeable in tests (pass explicit paths).
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO


@dataclass
class PullRequestEvent:
    number: int
    title: str
    labels: list[str]
    merged: bool
    base_ref: str
    # Used by [[release.packages]]: which packages the merge touched, and the PR's
    # link for the changelog entry. Empty when the payload lacks them.
    merge_commit_sha: str = ""
    html_url: str = ""


def read_event(path: str | None = None) -> dict:
    """Load the event payload JSON (GITHUB_EVENT_PATH). Empty dict if absent."""
    path = path or os.environ.get("GITHUB_EVENT_PATH")
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def parse_pull_request(event: dict) -> PullRequestEvent:
    """The PR in a ``pull_request`` (or legacy ``pull_request_target``) payload.

    Both events carry the same ``pull_request`` object, so one parser serves
    either. It also accepts a bare REST pull-request object wrapped as
    ``{"pull_request": pr}``: the list endpoints report a merge as ``merged_at``
    rather than the webhook's ``merged`` boolean, so either counts.
    """
    pr = event.get("pull_request", {}) or {}
    base = pr.get("base", {}) or {}
    return PullRequestEvent(
        number=pr.get("number") or event.get("number") or 0,
        title=pr.get("title", "") or "",
        labels=[label["name"] for label in pr.get("labels", []) if "name" in label],
        merged=bool(pr.get("merged") or pr.get("merged_at")),
        base_ref=base.get("ref", "") or "",
        merge_commit_sha=pr.get("merge_commit_sha", "") or "",
        html_url=pr.get("html_url", "") or "",
    )


def is_fork_pull_request(event: dict) -> bool:
    """Does the PR come from another repository (a fork)?

    Under ``pull_request`` such a run gets a read-only ``GITHUB_TOKEN`` and no
    secrets, so deputy cannot comment or label. Unknown (no repo info) is
    reported as not-a-fork; the write path still copes if it turns out to be one.
    """
    pr = event.get("pull_request", {}) or {}
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    return bool(head_repo and base_repo and head_repo.lower() != base_repo.lower())


def secrets_withheld_from(
    event: dict, *, event_name: str | None = None, actor: str | None = None
) -> str:
    """Who GitHub is withholding the repo's Actions secrets from in this run, or "".

    Under ``pull_request`` a fork PR gets no secrets, and a run Dependabot started
    reads the separate Dependabot secret store, so there ``secrets.X != ''`` is
    false whether or not X is set. ``pull_request_target`` runs do get secrets.

    The actor is ``GITHUB_ACTOR``, not the PR's author: it is what GitHub goes by,
    and a re-run keeps the original one.
    """
    if event_name is None:
        event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    if actor is None:
        actor = os.environ.get("GITHUB_ACTOR", "")
    if event_name != "pull_request":
        return ""
    if actor == "dependabot[bot]":
        return "Dependabot"
    return "fork PR" if is_fork_pull_request(event) else ""


@dataclass
class PushEvent:
    """The parts of a ``push`` payload tag-on-merge needs."""

    sha: str
    ref: str
    author_name: str = ""
    author_email: str = ""
    message: str = ""
    deleted: bool = False


def is_push_event(event: dict) -> bool:
    """A ``push`` payload (as opposed to a pull-request one)."""
    return "pull_request" not in event and ("after" in event or "head_commit" in event)


def parse_push(event: dict) -> PushEvent:
    head = event.get("head_commit") or {}
    author = head.get("author") or {}
    return PushEvent(
        sha=event.get("after") or head.get("id") or "",
        ref=event.get("ref", "") or "",
        author_name=author.get("name", "") or "",
        author_email=author.get("email", "") or "",
        message=head.get("message", "") or "",
        deleted=bool(event.get("deleted", False)),
    )


def is_rerun(attempt: str | None = None) -> bool:
    """Is this a re-run of a workflow run (``GITHUB_RUN_ATTEMPT`` above 1)?"""
    if attempt is None:
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    return attempt.isdecimal() and int(attempt) > 1


def workflow_run_id() -> str | None:
    """The workflow run's id (``GITHUB_RUN_ID``), which a re-run keeps; None outside Actions."""
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    return run_id if run_id.isascii() and run_id.isdecimal() else None


def append_step_summary(text: str, path: str | None = None) -> None:
    """Append markdown to the job summary (GITHUB_STEP_SUMMARY). No-op outside Actions."""
    path = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text.rstrip("\n") + "\n")


def escape_command_data(text: str) -> str:
    """Escape a workflow command's message, so it stays one line and is shown verbatim."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(
    level: str,
    message: str,
    *,
    summary_fn: Callable[[str], None] | None = None,
    stream: TextIO | None = None,
) -> None:
    """Show ``message`` on the run's page: a ``::level::`` annotation and a summary line.

    ``level`` is ``notice``, ``warning`` or ``error``. An annotation explains a
    result, it never changes one, so a summary file that cannot be written is ignored.
    ``stream`` is stdout unless given; the runner reads annotations from stderr as well.
    """
    print(f"::{level}::{escape_command_data(message)}", file=stream, flush=True)
    with contextlib.suppress(OSError):
        (summary_fn or append_step_summary)(
            f"**{level.capitalize()}:** {' '.join(message.split())}\n"
        )


def set_output(name: str, value: str, path: str | None = None) -> None:
    """Append a step output using the multiline-safe heredoc form.

    Always uses ``name<<DELIM`` framing and a trailing newline. This is
    deliberately robust: writing bare ``name=value`` lines is what let a prior
    ``semantic-release`` invocation (whose final line lacked a newline) swallow a
    following output and blank the PR comment. The heredoc form can't be
    corrupted by a neighbouring writer.
    """
    path = path or os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    delim = f"__ghout_{name}__"
    if delim in value:
        raise ValueError(f"output {name!r} value collides with delimiter {delim!r}")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{name}<<{delim}\n{value}\n{delim}\n")


def read_outputs(path: str) -> dict[str, str]:
    """Parse a GITHUB_OUTPUT file (heredoc and ``k=v`` forms). For tests/callers."""
    result: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line:
            name, delim = line.split("<<", 1)
            i += 1
            buf: list[str] = []
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            result[name] = "\n".join(buf)
        elif "=" in line:
            key, val = line.split("=", 1)
            result[key] = val
        i += 1
    return result
