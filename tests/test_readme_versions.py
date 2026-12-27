"""The README's examples name a deputy that has what they use, and stay current.

A copied `uses: Krande/deputy@<tag>` fails when that tag has no action.yml, and an
install command that names an old version lacks the documented features. The release
rewrites them (`version_variables` in deputy.toml), so they always name the version
in pyproject.toml.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

import pytest
from ruamel.yaml import YAML
from semantic_release.version.declarations.pattern import PatternVersionDeclaration
from semantic_release.version.version import Version

ROOT = pathlib.Path(__file__).resolve().parent.parent
RELEASE_WORKFLOW = ".github/workflows/tag-on-pr-merge.yaml"
# `uses: Krande/deputy@v1.2.3`, `...Krande/deputy.git@v1.2.3` and
# `...Krande/deputy.git --tag v1.2.3`; the last group is empty when no version follows.
REFERENCE = re.compile(r"(Krande/deputy(?:\.git)?(?:@| --tag )?)([^\s\"`]*)")


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _versions(readme: str) -> list[str]:
    return [version for _, version in REFERENCE.findall(readme)]


def _steps(node) -> list[dict]:
    """Every mapping with a `uses`, at whatever depth of a parsed YAML document."""
    if isinstance(node, list):
        return [step for item in node for step in _steps(item)]
    if isinstance(node, dict):
        own = [node] if "uses" in node else []
        return own + [step for value in node.values() for step in _steps(value)]
    return []


def _action_examples() -> list[dict]:
    blocks = re.findall(r"```yaml\n(.*?)```", _read("README.md"), flags=re.DOTALL)
    steps = [s for block in blocks for s in _steps(YAML(typ="safe").load(block))]
    return [s for s in steps if s["uses"].startswith("Krande/deputy@")]


def test_every_example_names_the_current_version():
    version = tomllib.loads(_read("pyproject.toml"))["project"]["version"]
    versions = _versions(_read("README.md"))
    assert versions
    assert set(versions) == {f"v{version}"}


def test_a_release_rewrites_every_example_and_nothing_else(tmp_path, monkeypatch):
    entries = tomllib.loads(_read("deputy.toml"))["release"]["version_variables"]
    original = _read("README.md")
    (tmp_path / "README.md").write_text(original, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    for entry in entries:
        if entry.startswith("README.md:"):
            declaration = PatternVersionDeclaration.from_string_definition(entry, "v{version}")
            declaration.update_file_w_version(Version.parse("98.7.6"))

    released = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert released == REFERENCE.sub(r"\g<1>v98.7.6", original)


def test_the_examples_pass_inputs_the_action_has():
    inputs = YAML(typ="safe").load(_read("action.yml"))["inputs"]
    required = {name for name, spec in inputs.items() if spec.get("required")}
    examples = _action_examples()
    assert examples
    for step in examples:
        assert required <= set(step["with"]) <= set(inputs)


@pytest.mark.parametrize("path", ["action.yml", RELEASE_WORKFLOW])
def test_actions_in_the_release_job_are_pinned_to_a_commit(path):
    # A tag can be moved to other code, which would then run beside the release key.
    uses = [s["uses"] for s in _steps(YAML(typ="safe").load(_read(path)))]
    external = [u for u in uses if not u.startswith("./")]
    assert external
    for ref in external:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), ref
