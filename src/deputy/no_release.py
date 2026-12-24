"""Why did a release run that exited 0 cut no release?

``semantic-release version`` exits 0 both when it released and when it decided not
to, so a merge that asked for a release can end in a green job without one. This
module compares the repository before and after the run -- is there a new tag? --
rather than reading semantic-release's streamed output, and names the reason.

It is only ever advisory. Its functions raise when git or the config cannot be
read; the caller must log that and leave the release's own result alone.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from .config import RELEASE_DEFAULTS
from .packages import flag_from_title
from .tags import git_output, list_tags, release_tags_containing


def release_settings(config_file: str) -> dict:
    """The semantic-release table of ``config_file`` (deputy's own, or a repo's)."""
    text = Path(config_file).read_text(encoding="utf-8")
    data = json.loads(text) if config_file.endswith(".json") else tomllib.loads(text)
    return data.get("tool", {}).get("semantic_release") or data.get("semantic_release") or {}


def release_tag_format(settings: dict) -> str:
    return settings.get("tag_format", RELEASE_DEFAULTS["tag_format"])


def why_no_release(
    tags_before: frozenset[str],
    *,
    flag: str,
    title: str,
    merge_sha: str,
    config_file: str,
    cwd: str | None = None,
) -> str | None:
    """The reason a run asked to release made no tag, or None when nothing is amiss.

    ``flag`` is the label's force flag, ``""`` for ``release-auto``. Under
    ``release-auto`` two outcomes without a tag are ordinary: the PR title asks for
    no release (``chore:``), or an earlier queued run already released the commit,
    because every run starts from the branch's tip.
    """
    if list_tags(cwd) - tags_before:
        return None
    settings = release_settings(config_file)

    asked = flag
    if not flag:
        title_flag = flag_from_title(title, settings.get("commit_parser_options"))
        if title_flag is None:
            return None
        asked = title_flag
        if release_tags_containing(merge_sha or "HEAD", release_tag_format(settings), cwd):
            return None
    level = asked.removeprefix("--")

    branch = git_output("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd).strip()
    branches = settings.get("branches") or RELEASE_DEFAULTS["branches"]
    # The same test semantic-release applies: re.match, first group that fits.
    patterns = [group.get("match", "(main|master)") for group in branches.values()]
    if not any(re.match(pattern, branch) for pattern in patterns):
        return (
            f"the checked-out branch {branch!r} is not a release branch "
            f"([release].branches matches {', '.join(repr(p) for p in patterns)})"
        )
    if flag:
        return (
            f"semantic-release was told to cut a {level} release, but exited 0 without "
            "creating a tag; its output above says why"
        )
    subject = git_output("log", "-1", "--format=%s", merge_sha or "HEAD", cwd=cwd).strip()
    return (
        f"the PR title {title!r} asks for a {level} release, but release-auto goes by the "
        f"commits since the last release and none of them asks for one (the merge "
        f"commit's subject is {subject!r})"
    )
