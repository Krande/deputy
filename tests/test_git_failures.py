"""A git command that fails around a release or a review is not passed over."""

from __future__ import annotations

import json

import pytest

from deputy.config import write_release_config
from deputy.flows import pr_review, tag_on_merge
from deputy.gitutils import seed_title_commit, stage_paths
from deputy.packages import release_packages
from fakes import FakeGitHubClient, OutputRecorder, pr_event
from release_repo import commit, git, make_release_repo, pyproject


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return make_release_repo(
        tmp_path,
        monkeypatch,
        {"pyproject.toml": pyproject("x", "1.0.0"), "a/pyproject.toml": pyproject("a", "1.0.0")},
        ("v1.0.0", "a-v1.0.0"),
    )


def _state(repo):
    refs = git(repo, "ls-remote", "origin")
    return git(repo, "rev-parse", "HEAD"), git(repo, "tag"), refs


def _merged(sha):
    return pr_event(title="fix: x", labels=["release-patch"], merged=True, merge_commit_sha=sha)


# ── git add before a release ──────────────────────────────────────────────────


def test_a_version_json_file_git_refuses_aborts_the_release(repo):
    sha = commit(repo, "fix: x", {".gitignore": "package.json\n"})
    (repo / "package.json").write_text(json.dumps({"version": "1.0.0"}, indent=2) + "\n")
    before = _state(repo)
    with pytest.raises(
        RuntimeError, match=r"for package\.json; this release was not committed or tagged"
    ):
        tag_on_merge(
            _merged(sha), config_file=write_release_config(), version_json=["package.json"]
        )
    assert _state(repo) == before


def test_a_package_changelog_git_refuses_aborts_the_release(repo):
    sha = commit(repo, "fix: x", {".gitignore": "CHANGELOG.md\n", "a/x.py": ""})
    packages = release_packages(
        {
            "release": {
                "packages": [
                    {"name": "a", "path": "a", "version_toml": ["a/pyproject.toml:project.version"]}
                ]
            }
        }
    )
    client = FakeGitHubClient()
    before = _state(repo)
    with pytest.raises(RuntimeError, match=r"git add failed .* for a/CHANGELOG\.md"):
        tag_on_merge(_merged(sha), client=client, packages=packages)
    assert _state(repo) == before
    assert client.created_releases == []


def test_stage_paths_stages(repo):
    (repo / "new.txt").write_text("x\n")
    stage_paths(["new.txt"])
    assert git(repo, "diff", "--cached", "--name-only") == "new.txt"


# ── the seed commit of a review ───────────────────────────────────────────────


def _review(title="feat: x", label="release-minor", **kwargs):
    client, out = FakeGitHubClient(), OutputRecorder()
    client.labels[7] = [label]
    rc = pr_review(
        pr_event(title=title, labels=[label]),
        client,
        has_source_key=True,
        set_output_fn=out,
        config_file=write_release_config(),
        **kwargs,
    )
    return rc, out.values["review_ok"], client.comments[0].body


def _refuse_commits(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)


def test_the_seed_commit_gives_the_preview(repo):
    rc, ok, body = _review(label="release-auto")
    assert (rc, ok) == (0, "true")
    assert 'Calculated next version: "1.1.0"' in body
    assert git(repo, "log", "-1", "--format=%s") == "feat: x"


def test_a_failed_seed_commit_leaves_the_version_open_and_the_result_alone(repo, capsys):
    _refuse_commits(repo)
    rc, ok, body = _review()
    assert (rc, ok) == (0, "true")
    assert "Could not determine the next version" in body
    assert "found no issues" in body
    assert "could not commit the PR title" in capsys.readouterr().out

    rc, ok, body = _review(title="not conventional")
    assert (rc, ok) == (1, "false")


def test_a_failed_seed_commit_with_packages(repo):
    _refuse_commits(repo)
    rc, _, body = _review(
        packages=release_packages({"release": {"packages": [{"name": "a", "path": "a"}]}})
    )
    assert rc == 0
    assert "Could not determine the next version" in body


def test_a_skipped_release_needs_no_seed_commit_to_say_so(repo):
    _refuse_commits(repo)
    _, _, body = _review(label="release-skip")
    assert "Skipping release (release-skip)" in body


def test_seeding_outside_a_repository_raises(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(Exception, match="git"):
        seed_title_commit("feat: x")
