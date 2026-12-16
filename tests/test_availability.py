"""Availability gates over HTTP, with the transport replaced (no network)."""

from __future__ import annotations

import json

import pytest

from deputy.availability import (
    AvailabilityError,
    HttpAvailability,
    anaconda_channel_name,
    parse_bearer_challenge,
    split_registry,
)


class Transport:
    """Answers HttpAvailability._get from a table of (method, url) -> response."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, *, token="", accept="", method="GET"):
        self.calls.append((method, url, token))
        key = (method, url)
        if key not in self.routes:
            return 404, b"", {}
        status, body, headers = self.routes[key]
        if callable(status):
            status = status(token)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return status, raw, headers


@pytest.fixture
def http(monkeypatch):
    avail = HttpAvailability()

    def install(routes):
        t = Transport(routes)
        monkeypatch.setattr(avail, "_get", t)
        return t

    avail.install = install
    return avail


def test_channel_names():
    assert anaconda_channel_name("conda-forge") == "conda-forge"
    assert anaconda_channel_name("https://conda.anaconda.org/conda-forge/") == "conda-forge"
    assert anaconda_channel_name("https://conda.example/main") is None


def test_split_registry():
    assert split_registry("ghcr.io/o/app") == ("ghcr.io", "o/app")
    assert split_registry("localhost:5000/app") == ("localhost:5000", "app")
    assert split_registry("o/app") == ("registry-1.docker.io", "o/app")
    assert split_registry("alpine") == ("registry-1.docker.io", "library/alpine")


def test_parse_bearer_challenge():
    h = 'Bearer realm="https://r.test/token",service="r.test",scope="repository:o/a:pull"'
    assert parse_bearer_challenge(h) == {
        "realm": "https://r.test/token",
        "service": "r.test",
        "scope": "repository:o/a:pull",
    }
    assert parse_bearer_challenge("Basic realm=x") == {}


def test_conda_versions_from_repodata(http):
    rd = {
        "packages": {"a-1.0.0-0.tar.bz2": {"name": "a", "version": "1.0.0", "timestamp": 1.7e12}},
        "packages.conda": {
            "a-1.1.0-0.conda": {"name": "a", "version": "1.1.0"},
            "b-9.0.0-0.conda": {"name": "b", "version": "9.0.0"},
        },
    }
    t = http.install({("GET", "https://ch.test/x/noarch/repodata.json"): (200, rd, {})})
    got = http.conda_versions("https://ch.test/x/", "a", ("noarch", "linux-64"))
    assert got == {"1.0.0": "2023-11-14T22:13:20Z", "1.1.0": None}
    # repodata is fetched once per (channel, subdir), then cached
    http.conda_versions("https://ch.test/x", "b", ("noarch", "linux-64"))
    assert len(t.calls) == 2  # noarch + the 404 linux-64, once each


def test_conda_versions_from_anaconda_api(http):
    files = {
        "files": [
            {"version": "2.0.0", "labels": ["main"], "attrs": {"subdir": "noarch"},
             "upload_time": "2026-01-01 00:00:00.000000+00:00"},
            {"version": "2.1.0", "labels": ["rc"], "attrs": {"subdir": "noarch"}},
            {"version": "2.2.0", "labels": ["main"], "attrs": {"subdir": "win-64"}},
        ]
    }  # fmt: skip
    http.install({("GET", "https://api.anaconda.org/package/conda-forge/pkg"): (200, files, {})})
    assert http.conda_versions("conda-forge", "pkg", ("noarch", "linux-64")) == {
        "2.0.0": "2026-01-01 00:00:00.000000+00:00"
    }


def test_conda_error_is_raised(http):
    http.install({("GET", "https://ch.test/x/noarch/repodata.json"): (500, b"", {})})
    with pytest.raises(AvailabilityError):
        http.conda_versions("https://ch.test/x", "a", ("noarch",))


def test_image_anonymous_token_flow(http):
    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    challenge = {"WWW-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    t = http.install(
        {
            ("HEAD", url): (lambda token: 200 if token == "anon" else 401, b"", challenge),
            (
                "GET",
                "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull",
            ): (200, {"token": "anon"}, {}),
        }
    )
    assert http.image_exists("ghcr.io/o/base", "1.0.0") is True
    assert t.calls[-1] == ("HEAD", url, "anon")


def test_image_missing(http):
    http.install({})
    assert http.image_exists("ghcr.io/o/base", "9.9.9", token="t") is False


def test_image_server_error_raises(http):
    http.install({("HEAD", "https://ghcr.io/v2/o/base/manifests/1.0.0"): (500, b"", {})})
    with pytest.raises(AvailabilityError):
        http.image_exists("ghcr.io/o/base", "1.0.0", token="t")
