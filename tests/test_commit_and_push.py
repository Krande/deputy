"""commit_and_push against a real repository with a bare origin."""

from __future__ import annotations

import subprocess

import pytest

from deputy.gitutils import commit_and_push
from release_repo import clone, commit, git, make_release_repo


@pytest.fixture
def work(tmp_path, monkeypatch):
    files = {"a.txt": "one\n", "other.txt": "one\n"}
    work = make_release_repo(tmp_path, monkeypatch, files=files, tags=())
    # The identity has to come from commit_and_push.
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{var}_NAME")
        monkeypatch.delenv(f"GIT_{var}_EMAIL")
    return work


def head(work) -> str:
    return git(work, "rev-parse", "HEAD")


def origin_head(work) -> str:
    return git(work.parent / "origin.git", "rev-parse", "main")


def test_commits_the_given_paths_and_pushes(work):
    before = head(work)
    (work / "a.txt").write_text("two\n", encoding="utf-8")
    (work / "other.txt").write_text("two\n", encoding="utf-8")
    (work / "new.txt").write_text("new\n", encoding="utf-8")

    commit_and_push(str(work), ["a.txt"], "chore: set a")

    assert origin_head(work) == head(work)
    assert git(work, "rev-parse", "HEAD^") == before
    assert git(work, "log", "-1", "--format=%s|%an|%ae|%cn|%ce") == (
        "chore: set a"
        "|deputy|deputy-bot@users.noreply.github.com"
        "|deputy|deputy-bot@users.noreply.github.com"
    )
    assert git(work, "show", "--format=", "--name-only", "HEAD") == "a.txt"
    assert git(work, "diff", "--name-only") == "other.txt"
    assert git(work, "ls-files", "--others", "--exclude-standard") == "new.txt"


def test_an_unchanged_file_makes_no_commit_and_no_push(work, capsys):
    # A commit that is still unpushed shows whether a push happened.
    pushed = origin_head(work)
    git(work, "-c", "user.name=x", "-c", "user.email=x@example.com",
        "commit", "-q", "--allow-empty", "-m", "chore: local")  # fmt: skip
    local = head(work)

    commit_and_push(str(work), ["a.txt"], "chore: set a")

    assert head(work) == local
    assert origin_head(work) == pushed
    assert "nothing to commit" in capsys.readouterr().out


def test_without_push_the_origin_is_left_alone(work):
    before = head(work)
    (work / "a.txt").write_text("two\n", encoding="utf-8")

    commit_and_push(str(work), ["a.txt"], "chore: set a", push=False)

    assert git(work, "rev-parse", "HEAD^") == before
    assert origin_head(work) == before


def test_a_refused_push_raises(work, tmp_path, monkeypatch):
    other = clone(tmp_path, "other", monkeypatch)
    git(other, "config", "user.name", "x")
    git(other, "config", "user.email", "x@example.com")
    ahead = commit(other, "chore: elsewhere")
    (work / "a.txt").write_text("two\n", encoding="utf-8")

    with pytest.raises(subprocess.CalledProcessError) as caught:
        commit_and_push(str(work), ["a.txt"], "chore: set a")

    assert "push" in caught.value.cmd
    assert origin_head(work) == ahead
