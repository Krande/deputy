"""deputy's rendered config against the semantic-release it actually pins.

The rest of the suite checks the rendered TOML as data. These tests hand it to
python-semantic-release itself, so a key its schema rejects, or a default it
reads differently, fails here instead of on a merged PR with no release.
"""

from __future__ import annotations

import subprocess
import tomllib

from semantic_release.cli.config import RawConfig
from semantic_release.commit_parser.conventional import ConventionalCommitParserOptions
from semantic_release.version.declarations.pattern import PatternVersionDeclaration
from semantic_release.version.version import Version

from deputy.config import render_release_config


def _rendered(overrides: dict | None = None) -> dict:
    return tomllib.loads(render_release_config(overrides))["tool"]["semantic_release"]


def _raw_config(tmp_path, overrides: dict | None = None) -> RawConfig:
    # RawConfig insists on a git repository at repo_dir.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return RawConfig.model_validate({**_rendered(overrides), "repo_dir": str(tmp_path)})


def test_defaults_validate_and_keep_8_5_1_behaviour(tmp_path):
    raw = _raw_config(tmp_path)
    assert raw.commit_parser == "conventional"
    # 10 would otherwise turn a 0.x project's next release into 1.0.0.
    assert raw.allow_zero_version is True
    assert raw.major_on_zero is True
    # 10 would otherwise leave a changelog without an insertion flag untouched.
    assert raw.changelog.mode.value == "init"
    assert raw.changelog.default_templates.mask_initial_release is False

    opts = ConventionalCommitParserOptions(**raw.commit_parser_options)
    assert opts.parse_squash_commits is False
    assert opts.ignore_merge_commits is False
    assert set(opts.allowed_tags) == {"chore", "feat", "fix"}


def test_repo_overrides_still_validate(tmp_path):
    # The shape bosun-style repos use: version files, a custom changelog
    # template dir and its jinja environment.
    raw = _raw_config(
        tmp_path,
        {
            "version_toml": ["pyproject.toml:project.version"],
            "version_variables": ["src/pkg/__init__.py:__version__", "README.md:--tag:tf"],
            "changelog": {"template_dir": "templates", "environment": {"autoescape": False}},
        },
    )
    assert raw.changelog.mode.value == "init"  # deep-merged, not replaced
    assert raw.changelog.template_dir == "templates"
    assert raw.changelog.environment.autoescape is False


def test_tf_version_variable_stamps_the_tag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    readme = tmp_path / "README.md"
    readme.write_text(
        "To pin a version:\n"
        "\n"
        "    pixi global install x --git https://example.invalid/x --tag v0.3.0\n"
        "\n"
        "Requires python 3.12.0 or newer.\n",
        encoding="utf-8",
    )
    rendered = _rendered({"version_variables": ["README.md:--tag:tf"]})
    [entry] = rendered["version_variables"]

    decl = PatternVersionDeclaration.from_string_definition(entry, rendered["tag_format"])
    decl.update_file_w_version(Version.parse("0.4.0"))

    assert readme.read_text(encoding="utf-8") == (
        "To pin a version:\n"
        "\n"
        "    pixi global install x --git https://example.invalid/x --tag v0.4.0\n"
        "\n"
        "Requires python 3.12.0 or newer.\n"
    )


def test_nf_version_variable_still_stamps_the_bare_number(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    init = tmp_path / "__init__.py"
    init.write_text('__version__ = "0.3.0"\n', encoding="utf-8")
    rendered = _rendered({"version_variables": ["__init__.py:__version__"]})

    decl = PatternVersionDeclaration.from_string_definition(
        rendered["version_variables"][0], rendered["tag_format"]
    )
    decl.update_file_w_version(Version.parse("0.4.0"))

    assert init.read_text(encoding="utf-8") == '__version__ = "0.4.0"\n'
