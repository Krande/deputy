"""This repository's own CI and PR-review workflows: what they run and what they may do."""

import re
from pathlib import Path

import pytest
from ruamel.yaml import YAML

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
#: The token rights each workflow declares, for all of its jobs.
RIGHTS = {
    "ci.yaml": {"contents": "read"},
    "pr-review.yaml": {"contents": "read", "pull-requests": "write"},
}
NAMES = list(RIGHTS)


def _load(name: str) -> dict:
    return YAML(typ="safe").load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _uses(workflow: dict) -> list[tuple[str, dict]]:
    """Every ``uses:`` of a job or a step, with the mapping that holds it."""
    found = []
    for job in workflow["jobs"].values():
        for entry in [job, *job.get("steps", [])]:
            if "uses" in entry:
                found.append((entry["uses"], entry))
    return found


@pytest.mark.parametrize("name", NAMES)
def test_other_repositories_actions_are_pinned_to_a_commit(name):
    remote = [uses for uses, _ in _uses(_load(name)) if not uses.startswith("./")]
    assert remote
    assert [uses for uses in remote if not re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses)] == []


def _rights_problems(workflow: dict, expected: dict) -> list[str]:
    """Where the token rights of a workflow differ from ``expected``."""
    problems = []
    if workflow.get("permissions") != expected:
        problems.append(f"top-level permissions: {workflow.get('permissions')!r}")
    for job_id, job in workflow["jobs"].items():
        if "permissions" in job:
            problems.append(f"job {job_id} has its own permissions")
    return problems


@pytest.mark.parametrize("name", NAMES)
def test_token_rights_are_exact(name):
    assert _rights_problems(_load(name), RIGHTS[name]) == []


@pytest.mark.parametrize(
    ("top", "job", "reported"),
    [
        ({"permissions": "write-all"}, {}, "top-level permissions: 'write-all'"),
        (
            {"permissions": {"contents": "write"}},
            {},
            "top-level permissions: {'contents': 'write'}",
        ),
        (
            {"permissions": {"contents": "read"}},
            {"permissions": "write-all"},
            "job build has its own permissions",
        ),
        ({}, {}, "top-level permissions: None"),
    ],
    ids=["write-all", "contents-write", "job-write-all", "no-permissions"],
)
def test_wider_or_missing_token_rights_are_reported(top, job, reported):
    workflow = {**top, "jobs": {"build": {"steps": [], **job}}}
    assert _rights_problems(workflow, {"contents": "read"}) == [reported]


@pytest.mark.parametrize("name", NAMES)
def test_checkout_does_not_keep_the_token(name):
    checkouts = [s for uses, s in _uses(_load(name)) if uses.startswith("actions/checkout@")]
    assert checkouts
    for step in checkouts:
        assert step.get("with", {}).get("persist-credentials") is False
