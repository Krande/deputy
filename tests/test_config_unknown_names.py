"""A top-level name in deputy.toml that deputy does not know is reported, never an error."""

from __future__ import annotations

import json
import pathlib
import re
import tomllib

import pytest

from deputy import cli
from deputy.config import KNOWN_NAMES, load_config
from fakes import FakeGitHubClient

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def outside_actions(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def _load(tmp_path, text):
    path = tmp_path / "deputy.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(str(path))


@pytest.mark.parametrize(
    ("text", "name", "nearest"),
    [
        ("[relase]\nversion_toml = []\n", "relase", "release"),
        ("[pr_reviews]\nmarker = 'x'\n", "pr_reviews", "pr_review"),
        ("[Release]\n", "Release", "release"),
        ("[[release-watch]]\nname = 'x'\n", "release-watch", "release_watch"),
        ("[[release_watch_groups]]\nname = 'x'\n", "release_watch_groups", "release_watch_group"),
        ("image = 'x'\n", "image", "images"),
    ],
)
def test_a_misspelled_name_is_reported_with_the_nearest_one(tmp_path, capsys, text, name, nearest):
    assert _load(tmp_path, text) == tomllib.loads(text)
    out, err = capsys.readouterr()
    assert out == ""
    (line,) = err.splitlines()
    assert line.startswith("deputy: warning: ")
    assert f"{name!r}" in line and f"did you mean {nearest!r}?" in line


def test_a_name_close_to_nothing_is_reported_without_a_guess(tmp_path, capsys):
    _load(tmp_path, "[something_newer]\nkey = 1\n")
    (line,) = capsys.readouterr().err.splitlines()
    assert "'something_newer'" in line and "did you mean" not in line


def test_each_unknown_name_is_reported_once(tmp_path, capsys):
    _load(tmp_path, "[[relase]]\na = 1\n[[relase]]\na = 2\n[imagse]\nb = 1\n")
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2
    assert "'relase'" in lines[0] and "'imagse'" in lines[1]


def test_in_actions_the_warning_is_an_annotation_on_stderr(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _load(tmp_path, "[relase]\n")
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("::warning::") and "'relase'" in err
    assert summary.read_text(encoding="utf-8").startswith("**Warning:** ")


@pytest.mark.parametrize("actions", ["", "true"])
def test_json_on_stdout_still_parses(tmp_path, monkeypatch, capsys, actions):
    monkeypatch.setenv("GITHUB_ACTIONS", actions)
    client = FakeGitHubClient()
    client.releases["owner/some-lib"] = "v1.3.0"
    monkeypatch.setattr(cli, "RestGitHubClient", lambda *a, **kw: client)
    (tmp_path / "pins.txt").write_text("some-lib==1.2.3\n", encoding="utf-8")
    config = tmp_path / "deputy.toml"
    config.write_text(
        "[relase]\n"
        "[[release_watch]]\n"
        "name = 'some-lib'\nrepo = 'owner/some-lib'\nfile = 'pins.txt'\n"
        "pattern = 'some-lib==([0-9.]+)'\n",
        encoding="utf-8",
    )
    argv = ["release-watch", "--all", "--dry-run", "--json"]
    assert cli.main([*argv, "--config", str(config), "--repo-dir", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["units"][0]["status"] == "changed"
    assert err.count("'relase'") == 1


def test_an_empty_file_and_no_file_are_silent(tmp_path, monkeypatch, capsys):
    _load(tmp_path, "# only defaults\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEPUTY_TOML", raising=False)
    (tmp_path / "deputy.toml").unlink()
    assert load_config() == {}
    assert capsys.readouterr() == ("", "")


def _toml_examples():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    return re.findall(r"^```toml\n(.*?)^```", readme, flags=re.MULTILINE | re.DOTALL)


def test_the_documented_examples_and_deputys_own_file_are_silent(tmp_path, capsys):
    examples = _toml_examples()
    used = set()
    for text in [*examples, (ROOT / "deputy.toml").read_text(encoding="utf-8")]:
        used |= set(_load(tmp_path, text))
    assert capsys.readouterr() == ("", "")
    assert used == set(KNOWN_NAMES)  # so the examples really cover every table


def test_every_top_level_name_the_code_reads_is_known():
    read = set()
    for path in (ROOT / "src" / "deputy").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        read |= set(re.findall(r"""\bcfg(?:\.get\(|\[)\s*["'](\w+)["']""", text))
    assert read == set(KNOWN_NAMES)
