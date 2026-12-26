"""constraints.txt is complete, and is what the CI tests.

The action installs deputy with that file, so a dependency missing from it would
be installed at whatever version is newest that day.
"""

import os
import re
import tomllib
from importlib.metadata import PackageNotFoundError, version
from importlib.metadata import requires as requirements_of
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
# Set by ci.yaml, which installs with the file: a difference then is a failure.
INSTALLED_WITH_CONSTRAINTS = "DEPUTY_INSTALLED_WITH_CONSTRAINTS"


def _applies(req, extras=()):
    return req.marker is None or any(req.marker.evaluate({"extra": e}) for e in ("", *extras))


def _pins():
    """`{name: version}` for the lines that apply to this Python and platform."""
    pins = {}
    for line in (ROOT / "constraints.txt").read_text(encoding="utf-8").splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        if not line:
            continue
        req = Requirement(line)
        exact = re.fullmatch(r"==([^*,]+)", str(req.specifier))
        assert exact, f"constraints.txt: {line!r} is not an exact version"
        if _applies(req):
            pins[canonicalize_name(req.name)] = exact[1]
    return pins


def _pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _installed_version(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def _runtime_dependencies(pins):
    """`{name: installed version or None}` for deputy's dependencies, transitively.

    Follows only what is installed at its pinned version: another version may
    have other requirements, which say nothing about the file. When everything
    is at its pinned version, as in the CI, that is the whole tree.
    """
    found = {}
    seen = set()
    queue = [(Requirement(r), ()) for r in _pyproject()["project"]["dependencies"]]
    while queue:
        req, parent_extras = queue.pop()
        name = canonicalize_name(req.name)
        key = (name, frozenset(req.extras))
        if key in seen or not _applies(req, parent_extras):
            continue
        seen.add(key)
        found[name] = _installed_version(name)
        if found[name] is not None and found[name] == pins.get(name):
            queue += [(Requirement(r), req.extras) for r in requirements_of(name) or []]
    return found


def test_every_runtime_dependency_is_in_the_file():
    pins = _pins()
    missing = sorted(_runtime_dependencies(pins).keys() - pins.keys())
    assert not missing, f"not in constraints.txt (its header says how to renew it): {missing}"


def test_the_build_backend_is_in_the_file():
    needed = {
        canonicalize_name(Requirement(r).name) for r in _pyproject()["build-system"]["requires"]
    }
    assert not needed - _pins().keys()


def test_the_installed_versions_are_the_ones_in_the_file():
    pins = _pins()
    different = {
        name: f"installed {installed}, constraints.txt {pins.get(name)}"
        for name, installed in _runtime_dependencies(pins).items()
        if installed != pins.get(name)
    }
    if different and not os.environ.get(INSTALLED_WITH_CONSTRAINTS):
        pytest.skip(
            f"deputy was not installed with `-c constraints.txt` "
            f"({len(different)} versions differ); the CI does this comparison"
        )
    assert not different
