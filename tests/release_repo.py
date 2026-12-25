"""A real repository, with a bare ``origin`` beside it, that semantic-release can release."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

URL = "https://github.com/owner/example.git"


def git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def make_release_repo(tmp_path, monkeypatch, files=None, tags=("v1.0.0",)) -> pathlib.Path:
    """``work`` cloned next to ``origin.git``, one commit, tagged ``tags``; cwd is ``work``."""
    for var in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{var}_NAME", "Some Dev")
        monkeypatch.setenv(f"GIT_{var}_EMAIL", "dev@example.com")
    config = tmp_path / "gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GH_TOKEN", "unused")
    # semantic-release reads these when it believes it runs in Actions.
    for var in ("GITHUB_ACTIONS", "GITHUB_OUTPUT"):
        monkeypatch.delenv(var, raising=False)
    # The `semantic-release` beside this interpreter, venv activated or not.
    monkeypatch.setenv(
        "PATH", str(pathlib.Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    )
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(tmp_path, "config", "--file", str(config), f"url.{tmp_path}/origin.git.insteadOf", URL)
    work = clone(tmp_path, "work", monkeypatch)
    git(work, "checkout", "-q", "-B", "main")
    commit(work, "chore: start", files or {"pyproject.toml": pyproject("x", "1.0.0")})
    for tag in tags:
        git(work, "tag", tag)
    git(work, "push", "-q", "-u", "origin", "main", "--tags")
    return work


def pyproject(name: str, version: str) -> str:
    return f'[project]\nname = "{name}"\nversion = "{version}"\n'


def clone(tmp_path, name: str, monkeypatch) -> pathlib.Path:
    """A fresh checkout of the origin, as every job gets one; cwd moves there."""
    git(tmp_path, "clone", "-q", URL, name)
    monkeypatch.chdir(tmp_path / name)
    return tmp_path / name


def commit(work, subject: str, files: dict[str, str] | None = None) -> str:
    """Commit ``files`` (or nothing), push the branch, return the sha."""
    for path, text in (files or {}).items():
        full = work / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "--allow-empty", "-m", subject)
    git(work, "push", "-q", "origin", "HEAD")
    return git(work, "rev-parse", "HEAD")
