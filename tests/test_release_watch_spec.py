"""Pure helpers behind groups/follows/pins: version specs, locations, --pin parsing."""

from __future__ import annotations

import pytest

from deputy.release_watch import (
    env_name,
    find_all_pinned,
    parse_pin_args,
    spec_satisfied,
    target_locations,
)


@pytest.mark.parametrize(
    ("version", "spec", "ok"),
    [
        ("0.58.5", ">=0.44.0,<0.59", True),
        ("0.59.0", ">=0.44.0,<0.59", False),
        ("0.54.1", ">=0.54.1,<0.55", True),
        ("0.55.0", ">=0.54.1,<0.55", False),
        ("0.25.3", "0.25.3.*", True),
        ("0.25.30", "0.25.3.*", False),
        ("1.2.7", "1.2", True),  # conda: a short bare version is a prefix
        ("1.3.0", "1.2", False),
        ("1.2.3", "1.2.3", True),
        ("1.2.4", "==1.2.3", False),
        ("1.2.9", "=1.2", True),
        ("1.4.0", "~=1.2", True),
        ("2.0.0", "~=1.2", False),
        ("0.5.0", "<1|>=3", True),
        ("2.0.0", "<1|>=3", False),
        ("1.0.0", "*", True),
        ("1.0.0", "!=1.0.0", False),
        ("1.1.0", "!=1.0.*", True),
        ("v1.2.3", ">=1.2", True),
    ],
)
def test_spec_satisfied(version, spec, ok):
    assert spec_satisfied(version, spec) is ok


def test_unreadable_spec_raises_rather_than_passing():
    with pytest.raises(ValueError):
        spec_satisfied("1.0.0", ">=banana")


def test_parse_pin_args():
    assert parse_pin_args(["a=1.2.3", "b = v2.0.0", "c==3.0.0", "d=latest"]) == {
        "a": "1.2.3",
        "b": "2.0.0",
        "c": "3.0.0",
        "d": "latest",
    }


@pytest.mark.parametrize("bad", ["a", "=1.0.0", "a=", "a=banana"])
def test_parse_pin_args_rejects(bad):
    with pytest.raises(ValueError):
        parse_pin_args([bad])


def test_parse_pin_args_rejects_duplicates():
    with pytest.raises(ValueError, match="twice"):
        parse_pin_args(["a=1.0.0", "a=2.0.0"])


def test_locations_and_legacy_spelling():
    assert target_locations({"name": "t", "files": ["a", "b"], "pattern": "p"}) == [
        ("a", "p"),
        ("b", "p"),
    ]
    locs = [{"file": "a", "pattern": "p"}, {"file": "a", "pattern": "q"}]
    assert target_locations({"name": "t", "locations": locs}) == [("a", "p"), ("a", "q")]


@pytest.mark.parametrize(
    "target",
    [
        {"name": "t", "locations": [{"file": "a", "pattern": "p"}], "pattern": "p"},
        {"name": "t", "locations": []},
        {"name": "t", "locations": [{"file": "a"}]},
    ],
)
def test_locations_validation(target):
    with pytest.raises(KeyError):
        target_locations(target)


def test_find_all_pinned_and_env_name():
    text = 'x = "1.0.0"\nx = "0.9.0"\n'
    assert find_all_pinned(text, r'x = "([^"]+)"') == ["1.0.0", "0.9.0"]
    assert env_name("DEPUTY_VERSION", "plugin-a.b") == "DEPUTY_VERSION_PLUGIN_A_B"
