"""A re-run tells its own release from another run's, and keeps the level its PR asks for.

Every job here is the real command in a fresh clone, with the real git and
semantic-release; only GitHub is a fake.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

import pytest

from deputy import cli, flows
from deputy.config import with_run_id
from deputy.packages import add_changelog_entry
from deputy.tags import level_given, message_with_run_id, release_run_id
from deputy.version import run_release
from fakes import FakeGitHubClient, api_pr, push_event
from release_repo import clone, commit, git, make_release_repo, pyproject

PACKAGES = "".join(
    f'[[release.packages]]\nname = "{n}"\npath = "{n}"\n'
    f'version_toml = ["{n}/pyproject.toml:project.version"]\n'
    for n in ("a", "b")
)


def _run_release(config_file, flag, *, version_json=()):
    """The real run, minus the GitHub Release (there is no GitHub here)."""

    def runner(cmd):
        cmd = [c for c in cmd if c != "--vcs-release"]
        assert cmd.pop(0) == "semantic-release"
        return subprocess.run([sys.executable, "-m", "semantic_release", *cmd, "--no-vcs-release"])

    return run_release(config_file, flag, runner, version_json=version_json)


class Jobs:
    """A repository whose merges are released by ``deputy tag-on-merge`` jobs."""

    def __init__(self, tmp_path, monkeypatch, toml="", files=None, tags=("v1.0.0",)):
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self.client = FakeGitHubClient()
        self.clones = 0
        for var in ("DEPUTY_CONFIG", "DEPUTY_TOML", "DEPUTY_DEFAULT_LABEL"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("GITHUB_REPOSITORY", "owner/example")
        monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: self.client)
        monkeypatch.setattr(flows, "run_release", _run_release)
        files = files or {"pyproject.toml": pyproject("x", "1.0.0")}
        self.dev = make_release_repo(tmp_path, monkeypatch, {**files, "deputy.toml": toml}, tags)

    def merge(self, number, title, label, files=None) -> str:
        git(self.dev, "pull", "-q", "--rebase", "origin", "main")
        sha = commit(self.dev, f"{title} (#{number})", files)
        self.client.commit_pulls[sha] = [
            api_pr(number=number, title=title, labels=[label], merge_commit_sha=sha)
        ]
        return sha

    def checkout(self):
        self.clones += 1
        return clone(self.tmp_path, f"job{self.clones}", self.monkeypatch)

    def run(self, sha, run_id, attempt=1, checkout=None) -> int:
        self.monkeypatch.chdir(checkout or self.checkout())
        event = self.tmp_path / "event.json"
        event.write_text(json.dumps(push_event(sha=sha)), encoding="utf-8")
        self.monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        self.monkeypatch.setenv("GITHUB_RUN_ID", run_id)
        self.monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
        return cli.main(["tag-on-merge"])

    def tags(self) -> list[str]:
        refs = git(self.dev, "ls-remote", "--tags", "--refs", "origin").splitlines()
        return sorted(ref.rsplit("/", 1)[1] for ref in refs)

    def released(self) -> list[str]:
        return [created[0] for created in self.client.created_releases]

    def git(self, *args) -> str:
        return git(self.tmp_path / "origin.git", *args)

    def two_merges(self, title, label, other_title, other_label, files=None) -> str:
        """The first merge's run fails because main moved; the second's releases both."""
        first = self.merge(7, title, label, files)
        early = self.checkout()
        second = self.merge(8, other_title, other_label, files and {f: "2\n" for f in files})
        assert self.run(first, "100", checkout=early) != 0
        assert self.run(second, "200") == 0
        return first


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    return lambda toml="", **kw: Jobs(tmp_path, monkeypatch, toml, **kw)


@pytest.fixture
def package_jobs(jobs):
    return lambda toml="": jobs(
        toml + PACKAGES,
        files={f"{n}/pyproject.toml": pyproject(n, "1.0.0") for n in ("a", "b")},
        tags=("a-v1.0.0", "b-v1.0.0"),
    )


def _warnings(capfd) -> list[str]:
    return [line for line in capfd.readouterr().out.splitlines() if line.startswith("::warning::")]


# ── another run released the merge ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("title", "label"), [("chore: drop x", "release-major"), ("feat!: drop x", "release-auto")]
)
def test_a_level_another_run_did_not_give_is_released(jobs, capfd, title, label):
    repo = jobs()
    first = repo.two_merges(title, label, "fix: y", "release-patch")
    assert repo.tags() == ["v1.0.0", "v1.0.1"]
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.0.1", "v2.0.0"]
    # Not this run's tag, so its missing Release does not get this PR's text.
    assert "v1.0.1" not in repo.released()
    assert "v1.0.1" in capfd.readouterr().out

    # Now there is a release of its own, and that one is finished.
    assert repo.run(first, "100", attempt=3) == 0
    assert repo.tags() == ["v1.0.0", "v1.0.1", "v2.0.0"]
    assert repo.released() == ["v2.0.0"]


@pytest.mark.parametrize(
    ("title", "label"), [("chore: drop x", "release-major"), ("feat!: drop x", "release-auto")]
)
def test_a_level_another_run_did_not_give_is_released_per_package(package_jobs, title, label):
    repo = package_jobs()
    files = {"a/x.py": "1\n", "b/x.py": "1\n"}
    first = repo.two_merges(title, label, "fix: y", "release-patch", files)
    old = ["a-v1.0.0", "a-v1.0.1", "b-v1.0.0", "b-v1.0.1"]
    assert repo.tags() == old
    repo.client.created_releases.clear()
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.tags() == sorted([*old, "a-v2.0.0", "b-v2.0.0"])
    assert repo.released() == ["a-v2.0.0", "b-v2.0.0"]


def test_a_level_another_run_gave_is_not_released_again(jobs, capfd):
    repo = jobs()
    first = repo.two_merges("fix: x", "release-patch", "feat: y", "release-minor")
    capfd.readouterr()
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.1.0"]
    assert repo.released() == []
    out = capfd.readouterr().out
    assert "PR #7 is already released in v1.1.0 by another run" in out
    assert "::warning::" not in out


def test_a_later_run_can_have_given_the_level(jobs):
    repo = jobs()
    first = repo.two_merges("feat!: x", "release-auto", "fix: y", "release-patch")
    assert repo.run(repo.merge(9, "chore: z", "release-major"), "300") == 0
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.0.1", "v2.0.0"]
    assert repo.released() == []


@pytest.mark.parametrize(
    ("label", "last"), [("release-auto", "v0.2.0"), ("release-major", "v1.0.0")]
)
def test_a_breaking_title_is_a_minor_while_major_on_zero_is_false(jobs, label, last):
    repo = jobs(
        "[release]\nmajor_on_zero = false\n",
        files={"pyproject.toml": pyproject("x", "0.1.0")},
        tags=("v0.1.0",),
    )
    first = repo.two_merges("feat!: x", label, "fix: y", "release-patch")
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.tags() == ["v0.1.0", "v0.1.1", last]


# ── this run's own release, or nobody knows whose ─────────────────────────────


def test_an_own_tag_gets_its_missing_release(jobs, capfd):
    repo = jobs()
    sha = repo.merge(7, "feat: x", "release-minor")
    assert repo.run(sha, "100") == 0
    assert repo.run(repo.merge(8, "fix: y", "release-patch"), "200") == 0
    capfd.readouterr()
    assert repo.run(sha, "100", attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.1.0", "v1.1.1"]
    assert repo.released() == ["v1.1.0"]
    assert repo.client.release_options == [{"prerelease": False, "latest": False}]
    assert _warnings(capfd) == []


def test_an_own_tag_is_found_behind_another_runs_tag(jobs):
    repo = jobs()
    first = repo.merge(7, "feat: x", "release-minor")
    second = repo.merge(8, "fix: y", "release-patch")
    assert repo.run(second, "200") == 0
    assert repo.run(first, "100") == 0  # a queued first attempt never looks
    assert repo.tags() == ["v1.0.0", "v1.0.1", "v1.1.0"]
    assert repo.run(first, "100", attempt=2) == 0
    assert repo.released() == ["v1.1.0"]


@pytest.mark.parametrize("label", ["release-major", "release-patch"])
def test_a_tag_without_a_run_id_is_kept_and_a_lower_level_warned_about(jobs, capfd, label):
    repo = jobs()
    sha = repo.merge(7, "chore: x", label)
    git(repo.dev, "tag", "v1.0.1")
    git(repo.dev, "push", "-q", "origin", "v1.0.1")
    assert repo.run(sha, "100", attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.0.1"]
    assert repo.released() == ["v1.0.1"]
    warnings = _warnings(capfd)
    if label == "release-patch":
        assert warnings == []
    else:
        (warning,) = warnings
        assert "PR #7 asks for a major release" in warning
        assert "v1.0.1" in warning


@pytest.mark.parametrize("run_id", ["", "x1"])
def test_without_a_run_id_nothing_is_added_and_nothing_bumped_twice(jobs, capfd, run_id):
    repo = jobs()
    first = repo.merge(7, "feat!: x", "release-major")
    second = repo.merge(8, "fix: y", "release-patch")
    assert repo.run(second, run_id) == 0
    message = "1.0.1\n\nAutomatically generated by python-semantic-release"
    assert repo.git("log", "-1", "--format=%B", "main") == message
    assert repo.run(first, run_id, attempt=2) == 0
    assert repo.tags() == ["v1.0.0", "v1.0.1"]
    assert len(_warnings(capfd)) == 1


def test_a_config_taken_as_it_is_gets_no_trailer(jobs, monkeypatch, tmp_path):
    repo = jobs()
    config = tmp_path / "own.toml"
    config.write_text(
        '[tool.semantic_release]\nversion_toml = ["pyproject.toml:project.version"]\n'
        "remote = { ignore_token_for_push = true }\n"
    )
    monkeypatch.setenv("DEPUTY_CONFIG", str(config))
    before = config.read_bytes()
    assert repo.run(repo.merge(7, "fix: x", "release-patch"), "100") == 0
    assert config.read_bytes() == before
    assert "v1.0.1" in repo.tags()
    assert "Deputy-Run-Id" not in repo.git("log", "--format=%B", "main")


def test_a_tag_on_another_tags_release_commit_has_no_known_run(jobs):
    repo = jobs()
    repo.run(repo.merge(7, "fix: x", "release-patch"), "100")
    git(repo.dev, "pull", "-q", "--tags", "origin", "main")
    git(repo.dev, "tag", "v1.0.2")
    repo.monkeypatch.chdir(repo.dev)
    message = "{version}\n\nx"
    assert release_run_id("v1.0.1", "v{version}", message) == "100"
    assert release_run_id("v1.0.2", "v{version}", message) is None


def test_the_given_level_goes_by_full_releases(tmp_path, monkeypatch):
    repo = make_release_repo(tmp_path, monkeypatch)
    commit(repo, "a")
    git(repo, "tag", "v1.1.0-rc.1")
    commit(repo, "b")
    git(repo, "tag", "v1.1.0-rc.2")
    assert level_given(["v1.1.0-rc.2"], "v{version}") == "--minor"
    git(repo, "tag", "v1.0.10")
    assert level_given(["v1.0.10"], "v{version}") == "--patch"
    assert level_given(["v1.0.0"], "v{version}") == "--major"  # from nothing


# ── the trailer ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message",
    [
        "chore: release {version}",
        "{version}\n\nSome text.\n",
        "{version}\n\nSome text.\n\nReviewed-by: A <a@example.com>\nSkip-Checks:true",
        "{version}\n\n---\nNote: this",
    ],
)
def test_git_reads_the_trailer_whatever_the_message_ends_in(tmp_path, monkeypatch, message):
    repo = make_release_repo(tmp_path, monkeypatch)
    text = message_with_run_id(message, "123")
    assert text.startswith(message.rstrip())
    old = git(repo, "interpret-trailers", "--parse", "--no-divider", _file(tmp_path, message))
    commit(repo, text.format(version="1.0.1"))
    trailers = git(repo, "log", "-1", "--format=%(trailers:only)").splitlines()
    assert [t.replace(" ", "") for t in trailers] == [
        *(t.replace(" ", "") for t in old.splitlines()),
        "Deputy-Run-Id:123",
    ]


def _file(tmp_path, text):
    path = tmp_path / "message"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_the_release_commit_carries_the_run_id_and_the_preview_does_not(package_jobs, monkeypatch):
    repo = package_jobs()
    assert repo.run(repo.merge(7, "fix: x", "release-patch", {"a/x.py": ""}), "100") == 0
    log = repo.git("log", "-1", "--format=%s|%(trailers:key=Deputy-Run-Id,valueonly)", "main")
    assert log.strip() == "a 1.0.1|100"

    seen = {}
    monkeypatch.setattr(cli, "pr_review", lambda *a, **kw: seen.update(kw) or 0)
    monkeypatch.setenv("GITHUB_TOKEN", "unused")
    assert cli.main(["pr-review"]) == 0
    with open(seen["config_file"], encoding="utf-8") as fh:
        assert "Deputy-Run-Id" not in fh.read()
    assert "Deputy-Run-Id" not in str([p.overrides for p in seen["packages"]])


def test_the_changelog_is_the_same_with_and_without_a_run_id(tmp_path, monkeypatch):
    toml = (
        '[release]\ncommit_message = "chore: release {version}"\n'
        '[release.changelog]\nexclude_commit_patterns = ["chore: hidden"]\n'
    )
    changelogs = []
    for ids in (("", "", ""), ("100", "200", "300")):
        path = tmp_path / f"with{ids[0]}"
        path.mkdir()
        repo = Jobs(path, monkeypatch, toml)
        for number, run_id in enumerate(ids, 1):
            repo.merge(number + 10, "chore: hidden", "release-skip")
            repo.merge(number + 20, "chore: shown", "release-skip")
            assert repo.run(repo.merge(number, f"fix: x{number}", "release-patch"), run_id) == 0
        assert repo.tags() == ["v1.0.0", "v1.0.1", "v1.0.2", "v1.0.3"]
        text = repo.git("show", "main:CHANGELOG.md")
        # The links name each repository's own commits.
        changelogs.append(re.sub(r"[0-9a-f]{7,40}|\d{4}-\d\d-\d\d", "x", text))
    assert changelogs[0] == changelogs[1]
    assert changelogs[1].count("- Shown") == 3
    assert "Hidden" not in changelogs[1]
    assert "Release 1.0" not in changelogs[1]


def test_the_users_exclusions_stay():
    assert with_run_id(None, None) == {}
    release = {"changelog": {"mode": "update", "exclude_commit_patterns": ["x"]}}
    changelog = with_run_id(release, "1")["changelog"]
    assert changelog["mode"] == "update"
    assert changelog["exclude_commit_patterns"][0] == "x"
    assert len(changelog["exclude_commit_patterns"]) == 2


# ── the branch was pushed, the tag was not ────────────────────────────────────


def test_a_refused_tag_push_does_not_double_the_changelog_entry(package_jobs, tmp_path):
    repo = package_jobs()
    sha = repo.merge(7, "feat: x", "release-minor", {"a/x.py": ""})
    hook = tmp_path / "origin.git" / "hooks" / "update"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\ncase "$1" in refs/tags/*) exit 1;; esac\n', encoding="utf-8")
    hook.chmod(0o755)
    assert repo.run(sha, "100") != 0
    assert repo.tags() == ["a-v1.0.0", "b-v1.0.0"]
    pushed = repo.git("rev-parse", "main")
    assert repo.git("log", "-1", "--format=%s", "main") == "a 1.1.0"

    hook.unlink()
    assert repo.run(sha, "100", attempt=2) == 0
    assert repo.tags() == ["a-v1.0.0", "a-v1.1.0", "b-v1.0.0"]
    assert repo.git("show", "main:a/CHANGELOG.md").count("## a-v1.1.0 ") == 1
    # Nothing was left to commit, so the tag is on the commit pushed before.
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "a-v1.1.0^{commit}") == pushed
    assert repo.released() == ["a-v1.1.0"]


def test_only_the_same_tags_heading_counts(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text("# CHANGELOG\n\n## a-v1.1.0-rc.1 (2026-01-01)\n\n## aa-v1.1.0 (2026-01-01)\n")
    add_changelog_entry(path, "## a-v1.1.0 (2026-01-02)\n\n* x\n")
    once = path.read_text()
    assert once.count("## a-v1.1.0 (") == 1
    add_changelog_entry(path, "## a-v1.1.0 (2026-01-03)\n\n* x\n")
    assert path.read_text() == once
