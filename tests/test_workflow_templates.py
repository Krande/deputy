"""The release workflow and the template in the README agree on how runs queue."""

from __future__ import annotations

import pathlib
import re

import pytest
from ruamel.yaml import YAML

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ".github/workflows/tag-on-pr-merge.yaml"


def _own_workflow() -> str:
    return (ROOT / WORKFLOW).read_text(encoding="utf-8")


def _readme_template() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", readme, flags=re.DOTALL)
    (block,) = [b for b in blocks if b.startswith(f"# {WORKFLOW}\n")]
    return block


@pytest.mark.parametrize("text", [_own_workflow, _readme_template])
def test_every_pending_release_run_is_kept(text):
    # The default queue holds one pending run and cancels it for a newer one, so
    # the middle one of three quick merges would never read its release label.
    # GitHub rejects `queue: max` together with `cancel-in-progress: true`.
    assert YAML(typ="safe").load(text())["concurrency"] == {
        "group": "release-main",
        "cancel-in-progress": False,
        "queue": "max",
    }
