"""Which packages a merge touched: rebase merges, moved files, non-ASCII paths."""

from __future__ import annotations

import pytest

from deputy.flows import pr_review, tag_on_merge
from deputy.github import GitHubError, RestGitHubClient
from deputy.packages import changed_files, release_packages
from fakes import FakeGitHubClient, OutputRecorder, pr_event
from release_repo import commit, git, make_release_repo

PACKAGES = release_packages(
    {"release": {"packages": [{"name": n, "path": p} for n, p in (("a", "a"), ("b", "bé"))]}}
)
TEXT = "".join(f"line {i}\n" for i in range(20))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return make_release_repo(tmp_path, monkeypatch, {"a/x.py": TEXT, "bé/y.py": TEXT})


def _released(sha, client) -> list[str]:
    released = []
    rc = tag_on_merge(
        pr_event(title="fix: x", labels=["release-patch"], merged=True, merge_commit_sha=sha),
        client=client,
        packages=PACKAGES,
        package_release_fn=lambda package, flag, pr: released.append(package.name) or 0,
    )
    assert rc == 0
    return released


def _rest_client(monkeypatch, *files) -> RestGitHubClient:
    client = RestGitHubClient("tok", "owner/repo")
    monkeypatch.setattr(client, "_request", lambda method, path, repo: list(files))
    return client


def test_a_non_ascii_path_is_reported_as_it_is(repo):
    sha = commit(repo, "fix: x", {"bé/ü \n.py": ""})
    assert changed_files(sha) == ["bé/ü \n.py"]


def test_a_moved_file_counts_for_both_packages(repo):
    git(repo, "mv", "a/x.py", "bé/x.py")
    sha = commit(repo, "fix: move")
    assert changed_files(sha) == ["a/x.py", "bé/x.py"]
    assert _released(sha, FakeGitHubClient()) == ["a", "b"]


def test_every_commit_of_a_rebase_merge_counts(repo):
    commit(repo, "fix: one", {"a/x.py": "1\n"})
    last = commit(repo, "fix: two", {"bé/y.py": "2\n"})
    client = FakeGitHubClient()
    client.pr_files[7] = ["a/x.py", "bé/y.py"]
    assert changed_files(last) == ["bé/y.py"]
    assert _released(last, client) == ["a", "b"]


def test_a_failing_pr_file_list_fails_the_release(repo):
    sha = commit(repo, "fix: x", {"a/x.py": "1\n"})
    client = FakeGitHubClient()

    def boom(number):
        raise GitHubError("HTTP 502", status=502)

    client.list_pr_files = boom  # type: ignore[method-assign]
    with pytest.raises(GitHubError):
        _released(sha, client)


def test_the_pr_file_list_names_both_paths_of_a_rename_only(monkeypatch):
    client = _rest_client(
        monkeypatch,
        {"filename": "a/new.py", "status": "renamed", "previous_filename": "bé/old.py"},
        {"filename": "a/copy.py", "status": "copied", "previous_filename": "c/source.py"},
        {"filename": "a/x.py", "status": "modified"},
    )
    assert client.list_pr_files(7) == ["a/new.py", "bé/old.py", "a/copy.py", "a/x.py"]


def test_the_comment_and_the_release_name_the_same_packages(repo, monkeypatch):
    git(repo, "mv", "a/x.py", "bé/x.py")
    sha = commit(repo, "fix: move")
    client = FakeGitHubClient()
    client.labels[7] = ["release-patch"]
    client.pr_files[7] = _rest_client(
        monkeypatch,
        {"filename": "bé/x.py", "status": "renamed", "previous_filename": "a/x.py"},
    ).list_pr_files(7)
    shown = []
    pr_review(
        pr_event(title="fix: x", labels=["release-patch"]),
        client,
        has_source_key=True,
        seed_fn=lambda title: None,
        set_output_fn=OutputRecorder(),
        packages=PACKAGES,
        package_lines_fn=lambda decision, title, touched: (
            shown.extend(p.name for p in touched) or "v"
        ),
    )
    assert shown == _released(sha, client) == ["a", "b"]
