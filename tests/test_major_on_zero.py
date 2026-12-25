"""``major_on_zero`` for [[release.packages]], against the real semantic-release."""

from __future__ import annotations

import subprocess

import pytest

from deputy.config import write_release_config
from deputy.flows import tag_on_merge
from deputy.labels import decide_bump
from deputy.packages import package_flag, release_packages
from deputy.version import next_version_noop, package_version_lines
from fakes import FakeGitHubClient, pr_event
from release_repo import commit, git, make_release_repo, pyproject


def _package(**release):
    (package,) = release_packages(
        {
            "release": {
                **release,
                "packages": [
                    {"name": "a", "path": "a", "version_toml": ["a/pyproject.toml:project.version"]}
                ],
            }
        }
    )
    return package


@pytest.mark.parametrize(
    ("release", "label", "tags", "expected"),
    [
        ({"major_on_zero": False}, "release-auto", ["a-v0.1.0"], "0.2.0"),
        ({"major_on_zero": False}, "release-auto", [], "0.1.0"),
        ({"major_on_zero": False}, "release-major", ["a-v0.1.0"], "1.0.0"),
        ({"major_on_zero": False}, "release-auto", ["a-v0.9.0", "a-v1.0.0"], "2.0.0"),
        ({}, "release-auto", ["a-v0.1.0"], "1.0.0"),
        (
            {"major_on_zero": False, "allow_zero_version": False},
            "release-auto",
            ["a-v0.1.0"],
            "1.0.0",
        ),
    ],
)
def test_the_comment_and_the_release_agree_with_semantic_release(
    tmp_path, monkeypatch, release, label, tags, expected
):
    # v5.0.0 is not this package's tag and must not count.
    repo = make_release_repo(
        tmp_path, monkeypatch, {"a/pyproject.toml": pyproject("a", "0.1.0")}, ["v5.0.0", *tags]
    )
    title = "feat!: drop the old format"
    sha = commit(repo, title, {"a/x.py": ""})
    package = _package(**release)

    if label == "release-auto":
        # What semantic-release makes of the same commit when nothing is forced.
        assert next_version_noop(write_release_config(package.overrides), None) == expected

    line = package_version_lines(decide_bump([label]), title, [package])
    assert f'next version "{expected}"' in line

    client = FakeGitHubClient()
    event = pr_event(title=title, labels=[label], merged=True, merge_commit_sha=sha)
    assert tag_on_merge(event, client=client, packages=[package]) == 0
    assert f"a-v{expected}" in git(repo, "tag").split()
    assert [created[0] for created in client.created_releases] == [f"a-v{expected}"]


def test_only_a_major_from_the_title_is_lowered():
    package = _package(major_on_zero=False)

    def flag(label_flag, title):
        return package_flag(label_flag, title, package, tags_fn=lambda: ["a-v0.3.0"])

    assert flag("", "feat!: x") == "--minor"
    assert flag("", "fix: x") == "--patch"
    assert flag("", "chore: x") is None
    assert flag("--major", "chore: x") == "--major"


def test_unreadable_tags_fail_the_release_but_not_the_comment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    package = _package(major_on_zero=False)
    with pytest.raises(RuntimeError, match="not a git repository"):
        package_flag("", "feat!: x", package)
    line = package_version_lines(
        decide_bump(["release-auto"]),
        "feat!: x",
        [package],
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="1.0.0\n", stderr=""),
    )
    assert line == " * ℹ️ a: could not determine the next version"
