"""Plain and image targets: the PR and the log name the earlier edits its commit holds."""

from __future__ import annotations

import pytest

from deputy.flows import release_watch
from deputy.release_watch import MARKER_TEMPLATE, render_pr_body
from fakes import FakeGitHubClient
from release_repo import git, make_release_repo

APP = "kind: Pod\nspec:\n  containers:\n    - name: web\n      image: registry.example/app:1.0.0\n"
FILES = {"pins.txt": "lib==1.0.0\n", "app.yaml": APP, "sub/pins.txt": "lib==1.0.0\n"}
FILES |= {"lock": "one\n", "other.txt": "one\n"}
PLAIN = {"name": "lib", "repo": "owner/lib", "file": "pins.txt", "pattern": "lib==([0-9.]+)"}
IMAGE = {
    "name": "app",
    "repo": "owner/app",
    "file": "app.yaml",
    "image": "registry.example/app",
    "containers": ["web"],
}
LINE = "[{}] had uncommitted changes before the run, which are part of the commit: {}"
NOTE = "\nHad uncommitted changes before the run, which are part of the commit:\n\n"
FOOTER = "\n_Opened automatically by `deputy release-watch`._\n"
both_kinds = pytest.mark.parametrize("target", [PLAIN, IMAGE], ids=["plain", "image"])


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return make_release_repo(tmp_path, monkeypatch, FILES)


@pytest.fixture
def client():
    client = FakeGitHubClient()
    client.releases = {"owner/lib": "v1.1.0", "owner/app": "v1.1.0"}
    return client


@pytest.fixture
def named(capsys):
    """The log lines about earlier edits."""
    return lambda: [x for x in capsys.readouterr().out.splitlines() if "had uncommitted" in x]


def _append(path, text="# edited\n"):
    path.write_text(path.read_text() + text)


@both_kinds
@pytest.mark.parametrize("staged", [False, True])
def test_an_edited_pin_file_is_named(repo, client, named, target, staged):
    _append(repo / target["file"])
    if staged:
        git(repo, "add", ".")
    _append(repo / "other.txt")
    assert release_watch([target], client, repo_dir=str(repo)) == 0
    (pr,) = client.pulls
    assert pr.body.endswith(f"{NOTE}- `{target['file']}`\n{FOOTER}")
    assert named() == [LINE.format(target["name"], target["file"])]
    assert git(repo, "show", f"{pr.head}:{target['file']}").endswith("# edited")
    assert git(repo, "status", "--porcelain") == "M other.txt"


def test_a_staged_file_is_named_on_the_first_pr_only(repo, client, named):
    _append(repo / "pins.txt")
    _append(repo / "lock")
    git(repo, "add", "lock")
    _append(repo / "lock", "# again\n")
    assert release_watch([PLAIN, IMAGE], client, repo_dir=str(repo)) == 0
    first, second = client.pulls
    assert first.body.endswith(f"{NOTE}- `lock`\n- `pins.txt`\n{FOOTER}")
    assert "uncommitted" not in second.body
    assert named() == [LINE.format("lib", "lock, pins.txt")]
    assert git(repo, "diff", "--name-only", "main", second.head) == "app.yaml"


def test_the_pr_that_gets_a_staged_file_after_a_failed_commit_names_it(repo, client, named):
    _append(repo / "lock")
    git(repo, "add", "lock")
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\n! grep -q lib "$1"\n')
    hook.chmod(0o755)
    assert release_watch([PLAIN, IMAGE], client, repo_dir=str(repo)) == 1
    (pr,) = client.pulls
    assert pr.head.endswith("/app") and f"{NOTE}- `lock`\n" in pr.body
    assert named() == [LINE.format("app", "lock")]


def test_no_edit_in_the_commit_no_note(repo, client, named):
    _append(repo / "other.txt")
    (repo / "mine.txt").write_text("untracked\n")
    assert release_watch([PLAIN, IMAGE], client, repo_dir=str(repo)) == 0
    marker = MARKER_TEMPLATE.format(name="lib")
    assert client.pulls[0].body == render_pr_body("lib", "1.0.0", "1.1.0", "owner/lib", marker)
    assert "uncommitted" not in client.pulls[1].body and named() == []


def test_a_staged_edit_the_checkout_no_longer_has_is_not_named(repo, client, named):
    _append(repo / "pins.txt")
    git(repo, "add", "pins.txt")
    (repo / "pins.txt").write_text(FILES["pins.txt"])
    assert release_watch([PLAIN], client, repo_dir=str(repo)) == 0
    assert "uncommitted" not in client.pulls[0].body and named() == []


def test_an_untracked_pin_file_gets_no_note(repo, client, named):
    git(repo, "rm", "-q", "--cached", "pins.txt")
    git(repo, "commit", "-qm", "chore: untrack")
    assert release_watch([PLAIN], client, repo_dir=str(repo)) == 0
    assert "uncommitted" not in client.pulls[0].body and named() == []


def test_files_below_a_subdirectory_are_named_from_the_root(repo, client, named):
    _append(repo / "sub" / "pins.txt")
    _append(repo / "pins.txt")
    _append(repo / "lock")
    git(repo, "add", "lock")
    assert release_watch([PLAIN], client, repo_dir=str(repo / "sub")) == 0
    assert named() == [LINE.format("lib", "lock, sub/pins.txt")]


@both_kinds
def test_a_dry_run_names_nothing(repo, client, named, target):
    _append(repo / target["file"])
    git(repo, "add", ".")
    assert release_watch([target], client, repo_dir=str(repo), dry_run=True) == 0
    assert named() == [] and client.pulls == []
