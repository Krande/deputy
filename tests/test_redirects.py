"""A redirect to another origin does not carry the token along.

Two real servers on 127.0.0.1: a different port is a different origin.
"""

from __future__ import annotations

import http.server
import json
import threading

import pytest

from deputy.availability import HttpAvailability
from deputy.github import RestGitHubClient
from deputy.redirects import _origin


class _Server(http.server.ThreadingHTTPServer):
    """Answers from ``routes`` and records ``(method, path, Authorization)``."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.redirects: dict[str, str] = {}
        self.bodies: dict[str, bytes] = {}
        self.seen: list[tuple[str, str, str | None]] = []


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        self.server.seen.append((self.command, path, self.headers.get("Authorization")))
        target = self.server.redirects.get(path)
        body = self.server.bodies.get(path, b"")
        self.send_response(302 if target else 200 if path in self.server.bodies else 404)
        if target:
            self.send_header("Location", target)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def servers(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    pair = (_Server(), _Server())
    for server in pair:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield pair
    for server in pair:
        server.shutdown()
        server.server_close()


RELEASE = "/repos/owner/lib/releases/latest"
AUTH = "Bearer tok"


def test_the_api_token_stays_on_its_origin(servers):
    api, other = servers
    api.redirects[RELEASE] = f"{other.url}/moved"
    other.bodies["/moved"] = b'{"tag_name": "v1.0.0"}'
    release = RestGitHubClient("tok", "owner/repo", api=api.url).latest_release("owner/lib")
    assert release is not None and release.tag_name == "v1.0.0"
    assert api.seen == [("GET", RELEASE, AUTH)]
    assert other.seen == [("GET", "/moved", None)]


@pytest.mark.parametrize("absolute", [True, False])
def test_a_redirect_on_the_same_origin_keeps_the_token(servers, absolute):
    api, _ = servers
    api.redirects[RELEASE] = f"{api.url}/moved" if absolute else "/moved"
    api.bodies["/moved"] = b'{"tag_name": "v1.0.0"}'
    assert RestGitHubClient("tok", "owner/repo", api=api.url).latest_release("owner/lib")
    assert api.seen == [("GET", RELEASE, AUTH), ("GET", "/moved", AUTH)]


def test_the_token_does_not_come_back_with_a_later_hop(servers):
    api, other = servers
    api.redirects[RELEASE] = f"{other.url}/hop"
    other.redirects["/hop"] = f"{api.url}/final"
    api.bodies["/final"] = b'{"tag_name": "v1.0.0"}'
    assert RestGitHubClient("tok", "owner/repo", api=api.url).latest_release("owner/lib")
    assert api.seen[-1] == ("GET", "/final", None)


def test_download_url_gets_the_token_but_its_redirect_target_does_not(servers):
    api, other = servers
    contents = "/repos/owner/lib/contents/big.txt"
    api.bodies[contents] = json.dumps(
        {"content": "", "download_url": f"{other.url}/raw/big.txt"}
    ).encode()
    other.redirects["/raw/big.txt"] = f"{api.url}/storage/big.txt"
    api.bodies["/storage/big.txt"] = b"text"
    client = RestGitHubClient("tok", "owner/repo", api=api.url)
    assert client.read_file("owner/lib", "big.txt", "v1.0.0") == "text"
    # The download_url itself is sent the token, even on another host.
    assert other.seen == [("GET", "/raw/big.txt", AUTH)]
    assert api.seen == [("GET", contents, AUTH), ("GET", "/storage/big.txt", None)]


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_an_availability_read_keeps_the_token_on_its_origin(servers, method):
    channel, other = servers
    channel.redirects["/noarch/repodata.json"] = f"{other.url}/blob"
    other.bodies["/blob"] = b"{}"
    status, _, _ = HttpAvailability(timeout=10)._get(
        f"{channel.url}/noarch/repodata.json", token="tok", method=method
    )
    assert status == 200
    assert channel.seen == [(method, "/noarch/repodata.json", AUTH)]
    assert [(path, auth) for _, path, auth in other.seen] == [("/blob", None)]


def test_origins_compare_by_scheme_host_and_effective_port():
    same = _origin("https://API.example.com/a")
    assert same == _origin("https://api.example.com:443/b")
    assert same != _origin("http://api.example.com/a")
    assert same != _origin("https://api.example.com:8443/a")
    assert same != _origin("https://cdn.example.com/a")
