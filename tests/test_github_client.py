"""RestGitHubClient against servers that page, stall, refuse or link elsewhere.

Every server is made up and listens on 127.0.0.1; a connection to any other host is
refused and recorded.
"""

from __future__ import annotations

import http.server
import json
import math
import socket
import threading
import urllib.parse

import pytest

from deputy import cli
from deputy.flows import pr_review
from deputy.github import Comment, GitHubError, RestGitHubClient, upsert_sticky_comment
from fakes import OutputRecorder, pr_event

TOKEN = "tok-123"
AUTH = f"Bearer {TOKEN}"
REPO = "/repos/owner/repo"
LIB = "/repos/owner/lib"
CONTENTS = f"{LIB}/contents/big.txt"


class _Server(http.server.ThreadingHTTPServer):
    """Serves ``lists`` page by page and ``bodies`` as they are; accepts any write."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.lists: dict[str, list[dict]] = {}
        self.cap = 100  # entries per page, whatever the request asks for
        self.pages = True  # False: ignore `page` and answer the whole list
        self.bodies: dict[str, bytes] = {}
        self.refuse: dict[str, int] = {}  # method or path -> status
        self.stall: str | None = None  # stop before the "headers" or in the "body"
        self.cut = False  # close the connection in the body
        self.released = threading.Event()
        self.seen: list[tuple[str, str, str | None]] = []  # method, path?query, token

    @property
    def queries(self) -> list[str]:
        return [path.partition("?")[2] for _, path, _ in self.seen]


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server

    def _serve(self) -> None:
        server = self.server
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        server.seen.append((self.command, self.path, self.headers.get("Authorization")))
        if server.stall == "headers":
            server.released.wait(5)
            return
        status, data = self._answer()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if server.stall == "body" or server.cut:
            self.wfile.write(data[:1])
            self.wfile.flush()
            if server.stall:
                server.released.wait(5)
            return
        self.wfile.write(data)

    def _answer(self) -> tuple[int, bytes]:
        server = self.server
        path, _, query = self.path.partition("?")
        asked = dict(urllib.parse.parse_qsl(query))
        status = server.refuse.get(path) or server.refuse.get(self.command)
        if len(server.seen) > 20:
            status = 508  # a client that never stops asking fails instead of hanging
        if status:
            return status, b'{"message": "refused"}'
        if self.command != "GET":
            return 200, b'{"id": 1}'
        if path in server.bodies:
            return 200, server.bodies[path]
        if path not in server.lists:
            return 404, b"{}"
        entries = server.lists[path]
        if server.pages:
            size = min(server.cap, int(asked["per_page"]))
            start = (int(asked.get("page", 1)) - 1) * size
            entries = entries[start : start + size]
        return 200, json.dumps(entries).encode()

    do_GET = do_POST = do_PATCH = do_DELETE = _serve

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(autouse=True)
def outside(monkeypatch):
    """The hosts other than 127.0.0.1 that were connected to; each one is refused."""
    hosts: list[str] = []
    connect = socket.create_connection

    def create_connection(address, *args, **kwargs):
        if address[0] != "127.0.0.1":
            hosts.append(address[0])
            raise ConnectionRefusedError(f"{address[0]} is not a test server")
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setenv("no_proxy", "*")
    return hosts


@pytest.fixture
def servers():
    pair = (_Server(), _Server())
    for server in pair:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield pair
    for server in pair:
        server.released.set()
        server.shutdown()
        server.server_close()


@pytest.fixture
def server(servers):
    return servers[0]


@pytest.fixture
def client(server):
    return RestGitHubClient(TOKEN, "owner/repo", api=server.url)


# -- lists ---------------------------------------------------------------------


def _pull(n: int, ref: str = "") -> dict:
    head = {"ref": ref or f"branch-{n}", "repo": {"full_name": "owner/repo"}}
    return {"number": n, "title": f"PR {n}", "head": head}


# method, argument, path, entry n as served, entry n as returned
LISTS = [
    pytest.param(
        "list_comments",
        7,
        f"{REPO}/issues/7/comments",
        lambda n: {"id": n, "body": f"text {n}"},
        lambda n: Comment(n, f"text {n}"),
        id="comments",
    ),
    pytest.param(
        "list_pr_files",
        7,
        f"{REPO}/pulls/7/files",
        lambda n: {"filename": f"f{n}.txt", "status": "modified"},
        lambda n: f"f{n}.txt",
        id="pr-files",
    ),
    pytest.param(
        "list_tags",
        "owner/lib",
        f"{LIB}/tags",
        lambda n: {"name": f"v{n}"},
        lambda n: f"v{n}",
        id="tags",
    ),
    pytest.param(
        "list_labels",
        7,
        f"{REPO}/issues/7/labels",
        lambda n: {"name": f"label-{n}"},
        lambda n: f"label-{n}",
        id="labels",
    ),
    pytest.param(
        "list_commit_pulls", "abc", f"{REPO}/commits/abc/pulls", _pull, _pull, id="commit-pulls"
    ),
]


def _queries(pages: int) -> list[str]:
    return [f"per_page=100&limit=100&page={n}" for n in range(1, pages + 1)]


@pytest.mark.parametrize("method, arg, path, served, returned", LISTS)
@pytest.mark.parametrize(
    "cap, count", [(30, 0), (30, 29), (30, 30), (30, 31), (30, 75), (100, 100), (100, 230)]
)
def test_a_list_is_read_until_a_page_is_empty(
    server, client, method, arg, path, served, returned, cap, count
):
    server.cap = cap
    server.lists[path] = [served(n) for n in range(count)]
    assert getattr(client, method)(arg) == [returned(n) for n in range(count)]
    assert server.queries == _queries(math.ceil(count / cap) + 1)


@pytest.mark.parametrize("method, arg, path, served, returned", LISTS)
@pytest.mark.parametrize("count", [1, 100, 120])
def test_a_server_that_ignores_page_gives_each_entry_once(
    server, client, method, arg, path, served, returned, count
):
    server.pages = False
    server.lists[path] = [served(n) for n in range(count)]
    assert getattr(client, method)(arg) == [returned(n) for n in range(count)]
    assert server.queries == _queries(2)


@pytest.mark.parametrize("count", [0, 29, 30, 31, 75])
def test_an_open_pr_is_searched_for_on_every_page(server, client, count):
    server.cap = 30
    server.lists[f"{REPO}/pulls"] = [_pull(n) for n in range(count)]
    assert client.find_open_pr("topic") is None
    assert len(server.seen) == math.ceil(count / 30) + 1
    server.lists[f"{REPO}/pulls"].append(_pull(900, "topic"))
    found = client.find_open_pr("topic")
    assert found is not None and found.number == 900


def test_the_open_pr_search_ends_on_a_server_that_ignores_page(server, client):
    server.pages = False
    server.lists[f"{REPO}/pulls"] = [_pull(n) for n in range(3)]
    assert client.find_open_pr("topic") is None
    assert len(server.seen) == 2


@pytest.mark.parametrize("branch", ["topic/plain", "topic/a&b #1", "a+b", "blåbær"])
def test_the_branch_name_arrives_whole_in_the_query(server, client, branch):
    server.lists[f"{REPO}/pulls"] = [_pull(3, branch)]
    found = client.find_open_pr(branch)
    assert found is not None and found.number == 3
    asked = urllib.parse.parse_qs(server.queries[0])
    assert asked["head"] == [f"owner:{branch}"]
    assert asked["page"] == ["1"]


def test_a_sticky_comment_on_the_third_page_is_updated(server, client):
    server.cap = 30
    comments = [{"id": n, "body": "text"} for n in range(75)]
    comments[70]["body"] = "<!-- MARK -->\nold"
    server.lists[f"{REPO}/issues/7/comments"] = comments
    assert upsert_sticky_comment(client, 7, "<!-- MARK -->", "<!-- MARK -->\nnew") == 70
    writes = [(method, path) for method, path, _ in server.seen if method != "GET"]
    assert writes == [("PATCH", f"{REPO}/issues/comments/70")]


# -- files over 1 MB -----------------------------------------------------------


@pytest.mark.parametrize("token", [TOKEN, ""])
@pytest.mark.parametrize("same_origin", [True, False])
def test_the_token_goes_to_a_download_url_on_the_apis_origin_only(servers, token, same_origin):
    api, other = servers
    host = api if same_origin else other
    link = f"{host.url}/raw/big.txt"
    api.bodies[CONTENTS] = json.dumps({"content": "", "download_url": link}).encode()
    host.bodies["/raw/big.txt"] = "blåbær".encode()
    client = RestGitHubClient(token, "owner/repo", api=api.url)
    assert client.read_file("owner/lib", "big.txt", "v1.0.0") == "blåbær"
    auth = AUTH if token and same_origin else None
    assert host.seen[-1] == ("GET", "/raw/big.txt", auth)


@pytest.mark.parametrize("same_origin", [True, False])
def test_a_refused_download_is_a_github_error(servers, same_origin):
    api, other = servers
    host = api if same_origin else other
    link = f"{host.url}/raw/big.txt?token=signed"
    api.bodies[CONTENTS] = json.dumps({"content": "", "download_url": link}).encode()
    host.refuse["/raw/big.txt"] = 403
    client = RestGitHubClient(TOKEN, "owner/repo", api=api.url)
    with pytest.raises(GitHubError) as caught:
        client.read_file("owner/lib", "big.txt", "v1.0.0")
    assert caught.value.status == 403
    message = str(caught.value)
    assert f"GET {host.url}/raw/big.txt" in message
    assert "HTTP 403" in message
    assert ("without the token" in message) is not same_origin
    # The link may carry a credential of its own.
    assert "signed" not in message
    assert TOKEN not in message


# -- no answer -----------------------------------------------------------------


def _assert_no_answer(caught, request: str) -> None:
    assert caught.value.status is None
    assert str(caught.value).startswith(f"{request} failed: ")
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("stall", ["headers", "body"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_stalled_answer_times_out(server, stall, method):
    server.stall = stall
    server.lists[f"{REPO}/issues/7/labels"] = [{"name": "one"}]
    client = RestGitHubClient(TOKEN, "owner/repo", api=server.url, timeout=0.2)
    with pytest.raises(GitHubError, match="timed out") as caught:
        if method == "GET":
            client._request("GET", "/issues/7/labels?per_page=1")
        else:
            client.create_comment(7, "text")
    path = "issues/7/labels?per_page=1" if method == "GET" else "issues/7/comments"
    _assert_no_answer(caught, f"{method} {server.url}{REPO}/{path}")


def test_a_stalled_download_times_out(servers):
    api, other = servers
    link = f"{other.url}/raw/big.txt"
    api.bodies[CONTENTS] = json.dumps({"content": "", "download_url": link}).encode()
    other.stall = "headers"
    client = RestGitHubClient("", "owner/repo", api=api.url, timeout=0.2)
    with pytest.raises(GitHubError, match="timed out") as caught:
        client.read_file("owner/lib", "big.txt", "v1.0.0")
    _assert_no_answer(caught, f"GET {link}")


def test_a_connection_closed_in_the_body_is_a_github_error(server, client):
    server.cut = True
    with pytest.raises(GitHubError) as caught:
        client.create_comment(7, "text")
    _assert_no_answer(caught, f"POST {server.url}{REPO}/issues/7/comments")


def test_a_refused_connection_is_a_github_error():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))  # bound, never listening
        url = f"http://127.0.0.1:{unused.getsockname()[1]}"
        with pytest.raises(GitHubError, match="refused") as caught:
            RestGitHubClient(TOKEN, "owner/repo", api=url).latest_release("owner/lib")
    _assert_no_answer(caught, f"GET {url}{LIB}/releases/latest")


def test_every_request_waits_thirty_seconds_at_most(server, client, monkeypatch):
    link = f"{server.url}/raw/big.txt"
    server.bodies[CONTENTS] = json.dumps({"content": "", "download_url": link}).encode()
    server.bodies["/raw/big.txt"] = b"text"
    timeouts = []
    connect = socket.create_connection

    def create_connection(address, timeout=None, *args, **kwargs):
        timeouts.append(timeout)
        return connect(address, timeout, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    client.read_file("owner/lib", "big.txt", "v1.0.0")
    client.create_comment(7, "text")
    assert timeouts == [30, 30, 30]


# -- pr-review through the command line ----------------------------------------


@pytest.fixture
def review(server, monkeypatch, tmp_path):
    """Runs ``deputy pr-review`` for PR 7 without the git and version parts."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps(pr_event(title="fix: x")), encoding="utf-8")
    for name in ("DEPUTY_API_URL", "DEPUTY_TOML", "DEPUTY_CONFIG", "DEPUTY_MARKER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_API_URL", server.url)
    monkeypatch.setenv("HAS_SOURCE_KEY", "true")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli,
        "pr_review",
        lambda *a, **kw: pr_review(
            *a,
            **kw,
            version_line_fn=lambda decision: " * v",
            seed_fn=lambda title: None,
            set_output_fn=OutputRecorder(),
        ),
    )
    server.lists[f"{REPO}/issues/7/labels"] = [{"name": "release-patch"}]
    server.lists[f"{REPO}/issues/7/comments"] = []
    return lambda: cli.main(["pr-review"])


def test_pr_review_talks_to_the_configured_api_only(server, review, outside):
    assert review() == 0
    assert outside == []
    assert {auth for _, _, auth in server.seen} == {AUTH}
    assert server.seen[-1][:2] == ("POST", f"{REPO}/issues/7/comments")


def test_pr_review_prefers_the_deputy_api_url(server, review, outside, monkeypatch):
    monkeypatch.setenv("GITHUB_API_URL", "https://git.example.com/api/v1")
    monkeypatch.setenv("DEPUTY_API_URL", server.url)
    assert review() == 0
    assert outside == []


@pytest.mark.parametrize("reads", [200, 401])
def test_a_token_the_api_does_not_know_fails_the_review(server, review, outside, capsys, reads):
    server.refuse["POST"] = 401
    if reads != 200:
        server.refuse["GET"] = reads
    assert review() == 1
    captured = capsys.readouterr()
    assert "deputy: error: POST" in captured.err
    assert "HTTP 401" in captured.err
    assert "read-only" not in captured.out + captured.err
    assert TOKEN not in captured.out + captured.err
    assert outside == []


def test_a_token_that_may_not_write_does_not_fail_the_review(server, review, outside, capsys):
    server.refuse["POST"] = 403
    assert review() == 0
    assert "the token is read-only" in capsys.readouterr().out
    assert outside == []
