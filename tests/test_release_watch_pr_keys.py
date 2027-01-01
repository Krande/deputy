"""label_on_update, pr_body and release_url on ungrouped release-watch targets."""

from __future__ import annotations

import pytest

from deputy import cli
from fakes import FakeGitHubClient
from release_repo import git, make_release_repo

PLAIN = """\
[[release_watch]]
name = "lib"
repo = "owner/lib"
file = "pins.txt"
pattern = 'lib==([0-9.]+)'
labels = ["release-patch"]
"""
IMAGE = """\
[[release_watch]]
name = "lib"
repo = "owner/lib"
image = "registry.example/lib"
file = "app.yaml"
containers = ["web"]
labels = ["release-patch"]
"""
FILES = {
    "pins.txt": "lib==1.0.0\n",
    "app.yaml": (
        "kind: Pod\nspec:\n  containers:\n"
        "    - name: web\n      image: registry.example/lib:1.0.0\n"
    ),
}
BRANCH = "deputy/release-watch/lib"
both_kinds = pytest.mark.parametrize("target", [PLAIN, IMAGE], ids=["plain", "image"])


@pytest.fixture
def client(monkeypatch):
    client = FakeGitHubClient()
    client.releases["owner/lib"] = "v1.1.0"
    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: client)
    return client


@pytest.fixture
def watch(tmp_path, monkeypatch, client):
    """Run ``release-watch --all`` in a real repository with these target keys."""
    repo = make_release_repo(tmp_path, monkeypatch, FILES)

    def run(target, keys="", *args):
        config = tmp_path / "deputy.toml"
        config.write_text(target + keys, encoding="utf-8")
        return cli.main(["release-watch", "--all", "--config", str(config), *args])

    run.repo = repo
    return run


@both_kinds
@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("label_on_update = false\n", ["release-minor"]),
        ("label_on_update = true\n", ["release-minor", "release-patch"]),
        ("", ["release-minor", "release-patch"]),
    ],
    ids=["false", "true", "unset"],
)
def test_a_changed_label_on_an_open_pr(watch, client, target, keys, expected):
    assert watch(target, keys) == 0
    (pr,) = client.pulls
    assert client.labels[pr.number] == ["release-patch"]  # always applied on open
    client.labels[pr.number] = ["release-minor"]

    client.releases["owner/lib"] = "v1.2.0"
    assert watch(target, keys) == 0
    (updated,) = client.pulls
    assert updated.number == pr.number and "1.2.0" in updated.title
    assert client.labels[pr.number] == expected


@both_kinds
def test_pr_body_is_added_to_the_body(watch, client, target):
    assert watch(target, 'pr_body = "Read the notes first."\n') == 0
    (pr,) = client.pulls
    assert pr.body.startswith("<!-- deputy-release-watch:lib -->\n")
    assert "\n\nRead the notes first.\n\n_Opened automatically" in pr.body


@both_kinds
def test_release_url_is_linked_in_the_body(watch, client, target):
    assert watch(target, 'release_url = "https://example.test/{name}/{version}"\n') == 0
    (pr,) = client.pulls
    assert "](https://example.test/lib/1.1.0)" in pr.body


def test_an_image_body_without_the_keys_is_unchanged(watch, client):
    assert watch(IMAGE) == 0
    assert client.pulls[0].body == (
        "<!-- deputy-release-watch:lib -->\n\n"
        "Sets **lib** to `registry.example/lib:1.1.0`.\n\n"
        "Currently:\n- `app.yaml` web: `registry.example/lib:1.0.0`\n\n"
        "Upstream: `owner/lib` — latest release.\n\n"
        "_Opened automatically by `deputy release-watch`._\n"
    )


def test_a_plain_target_without_the_keys_keeps_the_original_flow(watch, client):
    assert watch(PLAIN) == 0
    assert client.pulls[0].body == (
        "<!-- deputy-release-watch:lib -->\n\n"
        "Bumps **lib** from `1.0.0` to `1.1.0`.\n\n"
        "Upstream: `owner/lib` — release `1.1.0`.\n\n"
        "_Opened automatically by `deputy release-watch`._\n"
    )
    assert git(watch.repo, "log", "-1", "--format=%B", BRANCH) == "chore(lib): bump 1.0.0 -> 1.1.0"


def test_a_plain_target_with_a_key_keeps_its_branch_title_and_change(watch, client):
    """The engine's commit is titled like the PR; branch, PR title and files stay the same."""
    assert watch(PLAIN, "label_on_update = false\n") == 0
    (pr,) = client.pulls
    assert (pr.head, pr.title) == (BRANCH, "chore: bump lib to 1.1.0")
    assert git(watch.repo, "log", "-1", "--format=%B", BRANCH) == pr.title
    assert git(watch.repo, "show", "--format=", "--name-only", BRANCH) == "pins.txt"
    assert git(watch.repo, "show", f"{BRANCH}:pins.txt") == "lib==1.1.0"


def test_an_image_target_with_the_keys_is_still_refused_with_json(watch, client):
    assert watch(IMAGE, "label_on_update = false\n", "--json") == 1
    assert client.pulls == []


def test_a_plain_target_takes_branch_and_title_overrides(tmp_path, watch, client):
    config = tmp_path / "deputy.toml"
    config.write_text(PLAIN, encoding="utf-8")
    rc = cli.main(
        [
            "release-watch",
            "--config",
            str(config),
            "--target",
            "lib",
            "--branch",
            "bump/custom",
            "--title",
            "fix: {name} {version}",
        ]
    )
    assert rc == 0
    (pr,) = client.pulls
    assert (pr.head, pr.title) == ("bump/custom", "fix: lib 1.1.0")
    assert git(watch.repo, "log", "-1", "--format=%B", "bump/custom") == "fix: lib 1.1.0"
    assert git(watch.repo, "show", "bump/custom:pins.txt") == "lib==1.1.0"
