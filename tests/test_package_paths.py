"""``[[release.packages]].path``: spellings of one directory, and paths that own no file."""

from __future__ import annotations

import pytest

from deputy import cli
from deputy.config import ConfigError
from deputy.flows import tag_on_merge
from deputy.packages import release_packages, touched_packages
from fakes import FakeGitHubClient, pr_event
from release_repo import commit, git, make_release_repo, pyproject


def _packages(path, **keys):
    return release_packages({"release": {"packages": [{"name": "lib", "path": path, **keys}]}})


@pytest.mark.parametrize(
    "path",
    ["a/b", "./a/b", "a/b/", "a//b", "a/./b", "/a/b", "//a/b", ".\\a\\b", "a/c/../b", "././a/b/."],
)
def test_every_spelling_of_a_directory_is_the_plain_path(path):
    (package,) = _packages(path)
    assert package.path == "a/b"
    assert package.changelog_file == "a/b/CHANGELOG.md"
    assert touched_packages([package], ["a/b/x.py"]) == [package]
    assert touched_packages([package], ["a/bc/x.py", "a/x.py"]) == []


@pytest.mark.parametrize("path", [".", "./", "/", "a/..", "..", "../a", "a/../../b", "/../a", "C:/a", "c:\\a"])  # fmt: skip
def test_a_path_that_is_no_directory_in_the_repository_is_an_error(path):
    with pytest.raises(ConfigError) as error:
        _packages(path)
    assert "'lib'" in str(error.value) and repr(path) in str(error.value)


@pytest.mark.parametrize("command", ["pr-review", "tag-on-merge"])
def test_the_commands_that_release_stop_with_the_error(tmp_path, monkeypatch, capsys, command):
    config = tmp_path / "deputy.toml"
    config.write_text("[[release.packages]]\nname = 'lib'\npath = '.'\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    for flow in ("pr_review", "tag_on_merge"):
        monkeypatch.setattr(cli, flow, lambda *a, **kw: 0)
    with pytest.raises(SystemExit) as stopped:
        cli.main([command, "--config", str(config)])
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("deputy: error: ") and "'lib'" in err


def test_a_package_with_dot_slash_paths_is_released(tmp_path, monkeypatch):
    """The real git and semantic-release: version file, changelog and tag."""
    files = {"a/pyproject.toml": pyproject("lib", "1.0.0")}
    repo = make_release_repo(tmp_path, monkeypatch, files, ("lib-v1.0.0",))
    sha = commit(repo, "feat: x (#7)", {"a/x.py": ""})
    client = FakeGitHubClient()
    rc = tag_on_merge(
        pr_event(title="feat: x", labels=["release-auto"], merged=True, merge_commit_sha=sha),
        client=client,
        packages=_packages("./a", version_toml=["./a/pyproject.toml:project.version"]),
    )
    assert rc == 0
    assert [tag for tag, _, _ in client.created_releases] == ["lib-v1.1.0"]
    changed = git(repo, "show", "--format=", "--name-only", "HEAD").splitlines()
    assert changed == ["a/CHANGELOG.md", "a/pyproject.toml"]
    assert 'version = "1.1.0"' in (repo / "a/pyproject.toml").read_text(encoding="utf-8")
