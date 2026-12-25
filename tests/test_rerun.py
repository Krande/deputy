"""A re-run of a release job finishes the release; it does not cut another version."""

from __future__ import annotations

import pytest

from deputy import cli
from deputy.actions_io import is_rerun
from deputy.config import write_release_config
from deputy.flows import tag_on_merge
from deputy.github import GitHubError, RestGitHubClient
from deputy.packages import release_packages
from deputy.tags import release_tags_containing, tag_version
from fakes import FakeGitHubClient, api_pr, pr_event, push_event
from release_repo import clone, commit, git, make_release_repo, pyproject

PACKAGES = release_packages(
    {
        "release": {
            "packages": [
                {"name": n, "path": n, "version_toml": [f"{n}/pyproject.toml:project.version"]}
                for n in ("a", "b")
            ]
        }
    }
)


class Client(FakeGitHubClient):
    """Knows one merged PR per sha; ``fail`` maps a method name to the error it raises."""

    def __init__(self):
        super().__init__()
        self.fail: dict[str, Exception] = {}

    def merged(self, sha, title, label="release-minor", number=7):
        self.commit_pulls[sha] = [
            api_pr(number=number, title=title, labels=[label], merge_commit_sha=sha)
        ]
        return push_event(sha=sha)

    def create_release(self, *args, **kwargs):
        if "create_release" in self.fail:
            raise self.fail["create_release"]
        super().create_release(*args, **kwargs)

    def has_release(self, tag):
        if "has_release" in self.fail:
            raise self.fail["has_release"]
        return super().has_release(tag)


@pytest.fixture
def client():
    return Client()


SERVER_ERROR = GitHubError("HTTP 502", status=502)


# ── packages, with the real git and semantic-release ──────────────────────────


@pytest.fixture
def repo(tmp_path, monkeypatch):
    return make_release_repo(
        tmp_path,
        monkeypatch,
        {f"{n}/pyproject.toml": pyproject(n, "1.0.0") for n in ("a", "b")},
        ("a-v1.0.0", "b-v1.0.0"),
    )


def _remote_tags(repo) -> list[str]:
    refs = git(repo, "ls-remote", "--tags", "--refs", "origin").splitlines()
    return sorted(ref.rsplit("/", 1)[1] for ref in refs)


def test_a_half_finished_release_is_finished(repo, client, tmp_path, monkeypatch, capfd):
    sha = commit(repo, "feat: both (#7)", {"a/x.py": "", "b/x.py": ""})
    event = client.merged(sha, "feat: both")

    client.fail["create_release"] = SERVER_ERROR
    with pytest.raises(GitHubError):
        tag_on_merge(event, client=client, packages=PACKAGES)
    assert _remote_tags(repo) == ["a-v1.0.0", "a-v1.1.0", "b-v1.0.0"]
    assert client.created_releases == []

    client.fail.clear()
    fresh = clone(tmp_path, "rerun", monkeypatch)
    assert tag_on_merge(event, client=client, packages=PACKAGES, rerun=True) == 0
    assert _remote_tags(fresh) == ["a-v1.0.0", "a-v1.1.0", "b-v1.0.0", "b-v1.1.0"]
    notes = "* feat: both ([#7](https://github.com/o/r/pull/7))"
    assert client.created_releases == [
        ("a-v1.1.0", "a-v1.1.0", notes),
        ("b-v1.1.0", "b-v1.1.0", notes),
    ]
    out = capfd.readouterr().out
    assert "a: PR #7 is already released in a-v1.1.0; this re-run does not bump." in out
    assert "a: created the missing GitHub Release for a-v1.1.0." in out

    # Once more: everything is there, so nothing happens.
    clone(tmp_path, "again", monkeypatch)
    assert tag_on_merge(event, client=client, packages=PACKAGES, rerun=True) == 0
    assert len(_remote_tags(fresh)) == 4
    assert len(client.created_releases) == 2


def test_an_api_error_in_the_lookup_fails_before_any_bump(repo, client):
    # b is the released one, so a would be bumped first if the lookup came late.
    sha = commit(repo, "feat: both (#7)", {"a/x.py": "", "b/x.py": ""})
    git(repo, "tag", "b-v1.1.0")
    client.fail["has_release"] = SERVER_ERROR
    released = []
    with pytest.raises(GitHubError):
        tag_on_merge(
            client.merged(sha, "feat: both"),
            client=client,
            packages=PACKAGES,
            package_release_fn=lambda package, flag, pr: released.append(package.name) or 0,
            rerun=True,
        )
    assert released == []


def test_another_packages_tag_does_not_count(repo, client):
    sha = commit(repo, "feat: b (#7)", {"b/x.py": ""})
    git(repo, "tag", "a-v1.1.0")
    released = []
    rc = tag_on_merge(
        client.merged(sha, "feat: b"),
        client=client,
        packages=PACKAGES,
        package_release_fn=lambda package, flag, pr: released.append(package.name) or 0,
        rerun=True,
    )
    assert (rc, released, client.created_releases) == (0, ["b"], [])


# ── one package per repository ────────────────────────────────────────────────


@pytest.fixture
def single(tmp_path, monkeypatch):
    return make_release_repo(tmp_path, monkeypatch)


def _tag(event, client, **kwargs):
    calls, summary = [], []
    rc = tag_on_merge(
        event,
        client=client,
        config_file=write_release_config(),
        release_fn=lambda flag: (calls.append(flag), 0)[1],
        summary_fn=summary.append,
        **kwargs,
    )
    assert rc == 0
    return calls, summary


def test_a_rerun_takes_the_earliest_tag_and_creates_its_release(single, client):
    sha = commit(single, "feat: x (#7)")
    git(single, "tag", "nightly")
    git(single, "tag", "v1.1.0")
    commit(single, "feat: y (#8)")
    git(single, "tag", "v1.10.0")
    git(single, "tag", "v1.9.0")
    assert _tag(client.merged(sha, "feat: x"), client, rerun=True) == ([], [])
    assert [r[0] for r in client.created_releases] == ["v1.1.0"]
    # A newer version is out, so this one must not become the latest release.
    assert client.release_options == [{"prerelease": False, "latest": False}]


def test_a_missing_prerelease_is_created_as_one(single, client):
    sha = commit(single, "feat: x (#7)")
    git(single, "tag", "v1.1.0-rc.1")
    _tag(client.merged(sha, "feat: x"), client, rerun=True)
    assert client.release_options == [{"prerelease": True, "latest": True}]


def test_a_rerun_of_an_unreleased_merge_releases_it(single, client):
    sha = commit(single, "feat: x (#7)")
    calls, _ = _tag(client.merged(sha, "feat: x"), client, rerun=True)
    assert calls == ["--minor"]
    assert client.created_releases == []


def test_a_first_attempt_never_looks(single, client):
    # A queued run whose commit an earlier run's tag already contains.
    sha = commit(single, "feat: x (#7)")
    git(single, "tag", "v1.1.0")
    client.fail["has_release"] = AssertionError("looked")
    calls, _ = _tag(client.merged(sha, "feat: x"), client)
    assert calls == ["--minor"]


def test_without_a_client_the_release_is_only_warned_about(single, capsys):
    sha = commit(single, "feat: x (#7)")
    git(single, "tag", "v1.1.0")
    event = pr_event(title="feat: x", labels=["release-minor"], merged=True, merge_commit_sha=sha)
    calls, summary = _tag(event, None, rerun=True)
    assert calls == []
    assert "::warning::v1.1.0 already contains PR #7." in capsys.readouterr().out
    assert len(summary) == 1


def test_a_commit_git_does_not_know_fails_the_rerun(single, client):
    with pytest.raises(RuntimeError, match="git tag --contains"):
        _tag(client.merged("f" * 40, "feat: x"), client, rerun=True)


# ── pieces ────────────────────────────────────────────────────────────────────


def test_tag_version_follows_the_tag_format():
    assert tag_version("v1.2.3", "v{version}") == "1.2.3"
    assert tag_version("1.2.3-rc.1-a", "{version}-a") == "1.2.3-rc.1"
    assert tag_version("1.2.3-other-a", "{version}-a") is None
    assert tag_version("a-v1.2.3", "v{version}") is None
    assert tag_version("v1.2", "v{version}") is None


def test_tags_of_the_same_second_are_ordered_by_version(single):
    for tag in ("v1.10.0", "v1.9.0"):
        git(single, "tag", tag)
    assert release_tags_containing("HEAD", "v{version}") == ["v1.0.0", "v1.9.0", "v1.10.0"]


@pytest.mark.parametrize(
    ("attempt", "rerun"), [("", False), ("1", False), ("2", True), ("10", True), ("x", False)]
)
def test_is_rerun(attempt, rerun, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", attempt)
    assert is_rerun() is rerun


def test_the_cli_passes_the_attempt_on(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEPUTY_TOML", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(cli, "tag_on_merge", lambda event, **kw: seen.update(kw) or 0)
    assert cli.main(["tag-on-merge"]) == 0
    assert seen["rerun"] is True


def test_has_release_tells_missing_from_failing(monkeypatch):
    client = RestGitHubClient("tok", "owner/repo")
    answers = {"v1.0.0": None, "v1.1.0": 404, "v1.2.0": 500}

    def request(method, path, body=None, repo=None):
        status = answers[path.rsplit("/", 1)[1]]
        if status:
            raise GitHubError("failed", status=status)
        return {}

    monkeypatch.setattr(client, "_request", request)
    assert client.has_release("v1.0.0")
    assert not client.has_release("v1.1.0")
    with pytest.raises(GitHubError):
        client.has_release("v1.2.0")


def test_create_release_only_sends_the_options_that_differ(monkeypatch):
    client = RestGitHubClient("tok", "owner/repo")
    sent = []
    monkeypatch.setattr(client, "_request", lambda method, path, body: sent.append(body))
    client.create_release("v1.0.0", "v1.0.0", "x")
    client.create_release("v1.0.0-rc.1", "n", "x", prerelease=True, latest=False)
    assert sent == [
        {"tag_name": "v1.0.0", "name": "v1.0.0", "body": "x"},
        {
            "tag_name": "v1.0.0-rc.1",
            "name": "n",
            "body": "x",
            "prerelease": True,
            "make_latest": "false",
        },
    ]
