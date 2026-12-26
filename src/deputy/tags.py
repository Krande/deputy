"""Release tags of the local repository: which exist, what they contain, who made them."""

from __future__ import annotations

import re
import subprocess

_TIMEOUT_S = 60

# What semantic-release accepts as a version. A prerelease is "<token>.<number>",
# which also keeps "1.0.0-other" from passing for a version when one package's tag
# format is a suffix of another's.
_VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+\.\d+)?(?:\+[0-9A-Za-z.-]+)?"


#: The trailer of a release commit that names the workflow run it was made by.
RUN_ID_TRAILER = "Deputy-Run-Id"


def git_output(*args: str, cwd: str | None = None, stdin: str | None = None) -> str:
    """stdout of a git command; ``RuntimeError`` with git's own words when it fails."""
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=stdin,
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


def level_given(tags: list[str], tag_format: str, cwd: str | None = None) -> str | None:
    """The bump from the last release before ``tags`` to the newest of them, as a force flag.

    ``tags`` are the release tags that contain a commit, earliest first. A prerelease
    counts as the version it leads to, and never as the release before; without one
    before, the step is from 0.0.0, as for semantic-release.
    """
    earlier = git_output("tag", "--merged", f"refs/tags/{tags[0]}", cwd=cwd).splitlines()
    versions = [tag_version(tag, tag_format) for tag in earlier if tag not in tags]
    old = max((_numbers(v) for v in versions if v and "-" not in v), default=(0, 0, 0))
    new = max(_numbers(tag_version(tag, tag_format) or "0.0.0") for tag in tags)
    if new <= old:
        return None
    steps = zip(("--major", "--minor", "--patch"), old, new, strict=True)
    return next(flag for flag, before, after in steps if before != after)


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.split(r"[-+]", version)[0].split("."))


def message_with_run_id(message: str, run_id: str) -> str:
    """``message`` with the run id as a trailer, in the trailer block it may end in."""
    message = message.rstrip()
    trailers = git_output("interpret-trailers", "--parse", "--no-divider", stdin=message + "\n")
    gap = "\n" if trailers else "\n\n"
    return f"{message}{gap}{RUN_ID_TRAILER}: {run_id}"


def release_run_id(
    tag: str, tag_format: str, commit_message: str, cwd: str | None = None
) -> str | None:
    """The id of the workflow run that made ``tag``, or None when that can't be told.

    When no file changed, semantic-release tags the commit it finds, which can be the
    release commit of another tag. So the trailer only counts on a commit whose subject
    is the one ``commit_message`` gives this tag's version.
    """
    fields = f"--format=%s%x00%(trailers:key={RUN_ID_TRAILER},valueonly)"
    out = git_output("log", "-1", fields, f"refs/tags/{tag}^{{commit}}", cwd=cwd)
    subject, _, run_id = out.partition("\0")
    expected = commit_message.strip().split("\n\n")[0]
    expected = expected.replace("{version}", tag_version(tag, tag_format) or "")
    return run_id.strip() or None if subject.split() == expected.split() else None
