"""Availability gates over HTTP, with the transport replaced (no network)."""

from __future__ import annotations

import json
import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from deputy.availability import (
    AvailabilityError,
    HttpAvailability,
    anaconda_channel_name,
    parse_bearer_challenge,
    split_registry,
)
from deputy.redirects import open_url
from deputy.release_watch_plan import (
    ReleaseWatchEngine,
    run_units,
    unit_for_group,
    unit_for_target,
)
from fakes import FakeGitHubClient


@pytest.fixture(autouse=True)
def outside(monkeypatch):
    """Refuse any network connection outside 127.0.0.1."""
    connect = socket.create_connection

    def create_connection(address, *args, **kwargs):
        if address[0] != "127.0.0.1":
            raise AssertionError(f"unexpected connection to {address[0]}")
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setenv("no_proxy", "*")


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


# -- registry challenge headers, token exchange, and auth errors ---------------


@pytest.mark.parametrize(
    "header_name",
    [
        "WWW-Authenticate",
        "www-authenticate",
        "Www-Authenticate",
        "WWW-AUTHENTICATE",
        "Www-authenticate",
    ],
)
def test_image_challenge_header_is_case_insensitive(http, header_name):
    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    challenge = {header_name: 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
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


@pytest.mark.parametrize("token_status", [500, 502, 503, 400, 401, 404, 429])
def test_token_server_error_raises_instead_of_missing(http, token_status):
    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    challenge = {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    http.install(
        {
            ("HEAD", url): (401, b"", challenge),
            ("GET", token_url): (token_status, b"", {}),
        }
    )
    with pytest.raises(AvailabilityError, match=f"HTTP {token_status}"):
        http.image_exists("ghcr.io/o/base", "1.0.0")


@pytest.mark.parametrize("token_body", [{}, {"token": ""}, {"access_token": None}, {"token": 123}])
def test_token_server_without_token_raises_instead_of_missing(http, token_body):
    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    challenge = {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    http.install(
        {
            ("HEAD", url): (401, b"", challenge),
            ("GET", token_url): (200, token_body, {}),
        }
    )
    with pytest.raises(AvailabilityError):
        http.image_exists("ghcr.io/o/base", "1.0.0")


_UNPUBLISHED_IMAGE_URL = "https://ghcr.io/v2/o/app/manifests/1.1.0"
_UNPUBLISHED_TOKEN_URL = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fapp%3Apull"
_UNPUBLISHED_CHALLENGE = {
    "Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'
}

UNPUBLISHED_FIRST_IMAGE_ROUTES = [
    pytest.param(
        {
            ("HEAD", _UNPUBLISHED_IMAGE_URL): (lambda tok: 401, b"", _UNPUBLISHED_CHALLENGE),
            ("GET", _UNPUBLISHED_TOKEN_URL): (200, {"token": "anon"}, {}),
        },
        id="registry-401-after-anon-token",
    ),
    pytest.param(
        {("HEAD", _UNPUBLISHED_IMAGE_URL): (401, b"", {})},
        id="registry-401",
    ),
    pytest.param(
        {
            ("HEAD", _UNPUBLISHED_IMAGE_URL): (401, b"", _UNPUBLISHED_CHALLENGE),
            ("GET", _UNPUBLISHED_TOKEN_URL): (403, b"", {}),
        },
        id="token-server-403",
    ),
    pytest.param(
        {("HEAD", _UNPUBLISHED_IMAGE_URL): (403, b"", {})},
        id="registry-403",
    ),
    pytest.param(
        {
            ("HEAD", _UNPUBLISHED_IMAGE_URL): (
                lambda tok: 403 if tok == "anon" else 401,
                b"",
                _UNPUBLISHED_CHALLENGE,
            ),
            ("GET", _UNPUBLISHED_TOKEN_URL): (200, {"token": "anon"}, {}),
        },
        id="registry-403-after-anon-token",
    ),
]


@pytest.mark.parametrize("routes", UNPUBLISHED_FIRST_IMAGE_ROUTES)
def test_unpublished_first_image_counts_as_not_there_yet(http, routes):
    http.install(routes)
    assert http.image_exists("ghcr.io/o/app", "1.1.0") is False


@pytest.mark.parametrize("routes", UNPUBLISHED_FIRST_IMAGE_ROUTES)
def test_unpublished_first_image_waits_alone(http, tmp_path, routes):
    http.install(routes)
    (tmp_path / "app.txt").write_text("app==1.0.0\n", encoding="utf-8")
    target = {
        "name": "app",
        "repo": "o/app",
        "file": "app.txt",
        "pattern": r"app==([0-9.]+)",
        "available": {"image": "ghcr.io/o/app"},
    }
    client = FakeGitHubClient()
    client.releases["o/app"] = "v1.1.0"
    commits = []
    engine = ReleaseWatchEngine(
        {"app": target},
        client,
        availability=http,
        repo_dir=str(tmp_path),
        commit_fn=lambda *a, **kw: commits.append((a, kw)),
        log=lambda msg: None,
    )
    rc, report = run_units([unit_for_target(target)], engine)
    assert rc == 0
    (unit,) = report["units"]
    assert unit["status"] == "waiting"
    (t,) = unit["targets"]
    assert t["status"] == "waiting"
    assert "ghcr.io/o/app:1.1.0 does not exist yet" in t["notes"]
    assert (tmp_path / "app.txt").read_text(encoding="utf-8") == "app==1.0.0\n"
    assert commits == [] and client.pulls == []


@pytest.mark.parametrize("routes", UNPUBLISHED_FIRST_IMAGE_ROUTES)
def test_unpublished_first_image_in_group_does_not_fail_or_stop_group(http, tmp_path, routes):
    http.install(routes)
    (tmp_path / "app.txt").write_text("app==1.0.0\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("other==2.0.0\n", encoding="utf-8")
    targets = {
        "app": {
            "name": "app",
            "repo": "o/app",
            "file": "app.txt",
            "pattern": r"app==([0-9.]+)",
            "available": {"image": "ghcr.io/o/app"},
        },
        "other": {
            "name": "other",
            "repo": "o/other",
            "file": "other.txt",
            "pattern": r"other==([0-9.]+)",
        },
    }
    client = FakeGitHubClient()
    client.releases["o/app"] = "v1.1.0"
    client.releases["o/other"] = "v2.1.0"
    commits = []
    engine = ReleaseWatchEngine(
        targets,
        client,
        availability=http,
        repo_dir=str(tmp_path),
        changed_files=lambda d: set(),
        restore=lambda d, paths: None,
        commit_fn=lambda cwd, branch, paths, message, *, base, push: commits.append(
            {"branch": branch, "paths": list(paths), "message": message}
        ),
        log=lambda msg: None,
    )
    group = {"name": "stack", "targets": ["app", "other"]}
    rc, report = run_units([unit_for_group(group)], engine)
    assert rc == 0
    (unit,) = report["units"]
    assert unit["status"] == "changed"
    by_name = {t["name"]: t for t in unit["targets"]}
    assert by_name["app"]["status"] == "waiting"
    assert "ghcr.io/o/app:1.1.0 does not exist yet" in by_name["app"]["notes"]
    assert by_name["other"]["status"] == "ok" and by_name["other"]["to"] == "2.1.0"
    assert (tmp_path / "app.txt").read_text(encoding="utf-8") == "app==1.0.0\n"
    assert (tmp_path / "other.txt").read_text(encoding="utf-8") == "other==2.1.0\n"
    assert len(commits) == 1 and commits[0]["paths"] == ["other.txt"]
    assert len(client.pulls) == 1

    # With on_waiting = "wait", the group waits cleanly (rc == 0) rather than failing.
    (tmp_path / "other.txt").write_text("other==2.0.0\n", encoding="utf-8")
    wait_engine = ReleaseWatchEngine(
        targets,
        client,
        availability=http,
        repo_dir=str(tmp_path),
        commit_fn=lambda *a, **kw: commits.append((a, kw)),
        log=lambda msg: None,
    )
    rc_wait, report_wait = run_units([unit_for_group(group | {"on_waiting": "wait"})], wait_engine)
    assert rc_wait == 0
    assert report_wait["units"][0]["status"] == "waiting"


def test_image_missing_after_anonymous_token_exchange(http):
    url = "https://ghcr.io/v2/o/base/manifests/9.9.9"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    challenge = {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    http.install(
        {
            ("HEAD", url): (lambda tok: 404 if tok == "anon" else 401, b"", challenge),
            ("GET", token_url): (200, {"access_token": "anon"}, {}),
        }
    )
    assert http.image_exists("ghcr.io/o/base", "9.9.9") is False


def test_image_head_405_falls_back_to_get_with_mixed_case_challenge(http):
    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    challenge = {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    http.install(
        {
            ("HEAD", url): (405, b"", {}),
            ("GET", url): (lambda tok: 200 if tok == "anon" else 401, b"{}", challenge),
            ("GET", token_url): (200, {"token": "anon"}, {}),
        }
    )
    assert http.image_exists("ghcr.io/o/base", "1.0.0") is True


def test_token_server_5xx_fails_release_watch_instead_of_waiting(http, tmp_path):
    url = "https://ghcr.io/v2/o/base/manifests/1.1.0"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    challenge = {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'}
    http.install(
        {
            ("HEAD", url): (401, b"", challenge),
            ("GET", token_url): (503, b"", {}),
        }
    )
    (tmp_path / "app.txt").write_text("app==1.0.0\n", encoding="utf-8")
    target = {
        "name": "app",
        "repo": "o/app",
        "file": "app.txt",
        "pattern": r"app==([0-9.]+)",
        "available": {"image": "ghcr.io/o/base"},
    }
    client = FakeGitHubClient()
    client.releases["o/app"] = "v1.1.0"
    engine = ReleaseWatchEngine(
        {"app": target}, client, availability=http, repo_dir=str(tmp_path), log=lambda msg: None
    )
    rc, report = run_units([unit_for_target(target)], engine)
    assert rc == 1
    assert report["units"][0]["status"] == "error"
    assert "HTTP 503" in report["units"][0]["error"]


# -- conda labels, malformed JSON, timeouts, and broken HTTP answers -----------


def test_anaconda_empty_label_list_does_not_count_as_main(http):
    files = {
        "files": [
            {
                "version": "2.0.0",
                "labels": ["main"],
                "attrs": {"subdir": "noarch"},
                "upload_time": "2026-01-01 00:00:00.000000+00:00",
            },
            {
                "version": "2.1.0",
                "labels": [],
                "attrs": {"subdir": "noarch"},
                "upload_time": "2026-02-01 00:00:00.000000+00:00",
            },
        ]
    }
    http.install({("GET", "https://api.anaconda.org/package/conda-forge/pkg"): (200, files, {})})
    assert http.conda_versions("conda-forge", "pkg", ("noarch",)) == {
        "2.0.0": "2026-01-01 00:00:00.000000+00:00"
    }


@pytest.mark.parametrize(
    "bad_body",
    [b"", b"<html>502</html>", b'{"truncated":', b"\xff\xfe", b"[]", b"null", b'"oops"', b"123"],
)
def test_broken_json_raises_availability_error(http, bad_body):
    http.install({("GET", "https://ch.test/x/noarch/repodata.json"): (200, bad_body, {})})
    with pytest.raises(AvailabilityError):
        http.conda_versions("https://ch.test/x", "a", ("noarch",))

    http.install({("GET", "https://api.anaconda.org/package/conda-forge/pkg"): (200, bad_body, {})})
    with pytest.raises(AvailabilityError):
        http.conda_versions("conda-forge", "pkg", ("noarch",))

    url = "https://ghcr.io/v2/o/base/manifests/1.0.0"
    token_url = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fbase%3Apull"
    http.install(
        {
            ("HEAD", url): (
                401,
                b"",
                {"Www-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'},
            ),
            ("GET", token_url): (200, bad_body, {}),
        }
    )
    with pytest.raises(AvailabilityError):
        http.image_exists("ghcr.io/o/base", "1.0.0")


@pytest.mark.parametrize(
    "bad_repodata",
    [
        {"packages": ["not-a-dict"]},
        {"packages.conda": 123},
        {"packages": {"a-1.0.tar.bz2": "not-a-dict"}},
        {"packages": {"a-1.0.tar.bz2": {"name": "a", "version": None}}},
        {"packages": {"a-1.0.tar.bz2": {"name": "a", "version": ["1.0"]}}},
    ],
)
def test_malformed_repodata_structure_raises_availability_error(http, bad_repodata):
    http.install({("GET", "https://ch.test/x/noarch/repodata.json"): (200, bad_repodata, {})})
    with pytest.raises(AvailabilityError):
        http.conda_versions("https://ch.test/x", "a", ("noarch",))
    # A failed parse is not cached: once valid repodata is served, it succeeds.
    valid = {"packages": {"a-1.0.0-0.tar.bz2": {"name": "a", "version": "1.0.0"}}}
    http.install({("GET", "https://ch.test/x/noarch/repodata.json"): (200, valid, {})})
    assert http.conda_versions("https://ch.test/x", "a", ("noarch",)) == {"1.0.0": None}


@pytest.mark.parametrize(
    "bad_anaconda",
    [
        {"files": "not-a-list"},
        {"files": ["not-a-dict"]},
        {"files": [{"labels": "main", "attrs": {"subdir": "noarch"}, "version": "1.0.0"}]},
        {"files": [{"labels": ["main"], "attrs": "not-a-dict", "version": "1.0.0"}]},
        {"files": [{"labels": ["main"], "attrs": {"subdir": "noarch"}}]},
        {"files": [{"labels": ["main"], "attrs": {"subdir": "noarch"}, "version": 123}]},
        {
            "files": [
                {
                    "labels": ["main"],
                    "attrs": {"subdir": "noarch"},
                    "version": "1.0.0",
                    "upload_time": 123,
                }
            ]
        },
    ],
)
def test_malformed_anaconda_structure_raises_availability_error(http, bad_anaconda):
    http.install(
        {("GET", "https://api.anaconda.org/package/conda-forge/pkg"): (200, bad_anaconda, {})}
    )
    with pytest.raises(AvailabilityError):
        http.conda_versions("conda-forge", "pkg", ("noarch",))


class _StandInServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _StandInHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.mode = "ok"
        self.released = threading.Event()


class _StandInHandler(BaseHTTPRequestHandler):
    server: _StandInServer

    def _serve(self) -> None:
        mode = self.server.mode
        if mode == "stall-headers":
            self.server.released.wait(5)
            return
        if mode == "stall-body":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{")
            self.wfile.flush()
            self.server.released.wait(5)
            return
        if mode == "truncated-length":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        if mode == "bad-redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:99999/noarch/repodata.json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "bad-realm":
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer realm="not-a-url",service="reg.test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "registry-www-authenticate":
            if self.path.startswith("/token"):
                body = b'{"token": "anon"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.headers.get("Authorization") == "Bearer anon":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(b"{}")
                return
            self.send_response(401)
            self.send_header(
                "Www-Authenticate",
                f'Bearer realm="{self.server.url}/token",service="reg.test"',
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

    do_GET = do_HEAD = _serve

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def standin_server():
    srv = _StandInServer()
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    yield srv
    srv.released.set()
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("mode", ["stall-headers", "stall-body"])
def test_http_timeout_raises_availability_error(standin_server, mode):
    standin_server.mode = mode
    avail = HttpAvailability(timeout=0.15)
    with pytest.raises(AvailabilityError, match="timed out"):
        avail.conda_versions(standin_server.url, "pkg", ("noarch",))


@pytest.mark.parametrize("mode", ["truncated-length", "bad-redirect"])
def test_http_broken_response_raises_availability_error(standin_server, mode):
    standin_server.mode = mode
    avail = HttpAvailability(timeout=1.0)
    with pytest.raises(AvailabilityError):
        avail.conda_versions(standin_server.url, "pkg", ("noarch",))


@pytest.mark.parametrize(
    "raw_wire",
    [
        pytest.param(b"NOT-HTTP\r\n\r\n", id="bad-status-line"),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab",
            id="truncated-chunked",
        ),
        pytest.param(b"", id="empty-close"),
    ],
)
def test_raw_wire_broken_answer_raises_availability_error(raw_wire):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]

    def serve():
        conn, _ = sock.accept()
        conn.recv(4096)
        if raw_wire:
            conn.sendall(raw_wire)
        conn.close()
        sock.close()

    threading.Thread(target=serve, daemon=True).start()
    avail = HttpAvailability(timeout=1.0)
    with pytest.raises(AvailabilityError):
        avail.conda_versions(f"http://127.0.0.1:{port}", "pkg", ("noarch",))


def test_http_image_exists_reads_mixed_case_challenge_over_urllib(standin_server, monkeypatch):
    standin_server.mode = "registry-www-authenticate"

    def local_open(req, **kwargs):
        if req.full_url.startswith("https://reg.test/"):
            rewritten = urllib.request.Request(
                standin_server.url + req.full_url.removeprefix("https://reg.test"),
                headers=dict(req.header_items()),
                method=req.get_method(),
            )
            return open_url(rewritten, **kwargs)
        return open_url(req, **kwargs)

    monkeypatch.setattr("deputy.availability.open_url", local_open)
    assert HttpAvailability(timeout=2.0).image_exists("reg.test/o/base", "1.0.0") is True


def test_http_image_exists_broken_realm_url_raises_availability_error(standin_server, monkeypatch):
    def local_open(req, **kwargs):
        if req.full_url.startswith("https://reg.test/"):
            rewritten = urllib.request.Request(
                standin_server.url + req.full_url.removeprefix("https://reg.test"),
                headers=dict(req.header_items()),
                method=req.get_method(),
            )
            return open_url(rewritten, **kwargs)
        return open_url(req, **kwargs)

    standin_server.mode = "bad-realm"
    monkeypatch.setattr("deputy.availability.open_url", local_open)
    with pytest.raises(AvailabilityError):
        HttpAvailability(timeout=2.0).image_exists("reg.test/o/base", "1.0.0")
