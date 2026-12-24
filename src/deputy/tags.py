"""Release tags of the local repository: which exist, and which contain a commit."""

from __future__ import annotations

import re
import subprocess

_TIMEOUT_S = 60

# What semantic-release accepts as a version. A prerelease is "<token>.<number>",
# which also keeps "1.0.0-other" from passing for a version when one package's tag
# format is a suffix of another's.
_VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+\.\d+)?(?:\+[0-9A-Za-z.-]+)?"


def git_output(*args: str, cwd: str | None = None) -> str:
    """stdout of a git command; ``RuntimeError`` with git's own words when it fails."""
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=_TIMEOUT_S,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


def list_tags(cwd: str | None = None) -> frozenset[str]:
    """Every tag in the local repository."""
    return frozenset(git_output("tag", "--list", cwd=cwd).splitlines())


def tag_version(tag: str, tag_format: str) -> str | None:
    """The version ``tag`` names under ``tag_format``, or None when it is no such tag."""
    before, _, after = tag_format.partition("{version}")
    m = re.fullmatch(f"{re.escape(before)}({_VERSION}){re.escape(after)}", tag)
    return m.group(1) if m else None


def release_tags_containing(sha: str, tag_format: str, cwd: str | None = None) -> list[str]:
    """The release tags whose history contains ``sha``, earliest first.

    Ordered by when the tag was made; tags of the same second by version.
    """
    out = git_output(
        "tag", "--contains", sha, "--sort=version:refname", "--sort=creatordate", cwd=cwd
    )
    return [tag for tag in out.splitlines() if tag_version(tag, tag_format) is not None]
