"""What RestGitHubClient sends and how it reads the answers.

A real server on 127.0.0.1 records each request and gives the answers a test queued.
"""

from __future__ import annotations

import base64
import http.server
import json
import threading
from dataclasses import dataclass
from email.message import Message

import pytest

from deputy.github import Comment, GitHubError, PullRequest, Release, RestGitHubClient

REPO = "/repos/owner/repo"
LIB = "/repos/owner/lib"


@dataclass
class _Request:
    method: str
    path: str  # with the query
    headers: Message
    body: bytes

    def json(self):
        return json.loads(self.body)


class _Server(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.answers: list[tuple[int, bytes, int | None]] = []
        self.seen: list[_Request] = []

    def answer(self, data=None, *, status: int = 200, length: int | None = None) -> None:
        """Queue one answer: bytes as they are, anything else as JSON, None as no body.

        A ``length`` above that of the body makes it arrive cut off.
        """
        if not isinstance(data, bytes):
            data = b"" if data is None else json.dumps(data).encode()
        self.answers.append((status, data, length))

    @property
    def paths(self) -> list[str]:
        return [request.path for request in self.seen]


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server

    def _serve(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append(_Request(self.command, self.path, self.headers, body))
        queue = self.server.answers
        status, data, length = queue.pop(0) if queue else (599, b"nothing queued", None)
        self.send_response(status)
        if status != 204:
            self.send_header("Content-Length", str(len(data) if length is None else length))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = _serve

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = _Server()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(server):
    return RestGitHubClient("tok", "owner/repo", api=server.url)


# -- paging --------------------------------------------------------------------

# method, arguments, path without the page number, item n as sent, item n as returned
PAGED = [
    pytest.param(
        "list_comments",
        (7,),
        f"{REPO}/issues/7/comments?per_page=100&limit=100&page=",
        lambda n: {"id": n, "body": f"text {n}"},
        lambda n: Comment(n, f"text {n}"),
        id="comments",
    ),
    pytest.param(
        "list_pr_files",
        (7,),
        f"{REPO}/pulls/7/files?per_page=100&limit=100&page=",
        lambda n: {"filename": f"f{n}.txt", "status": "modified"},
        lambda n: f"f{n}.txt",
        id="pr-files",
    ),
    pytest.param(
        "list_tags",
        ("owner/lib",),
        f"{LIB}/tags?per_page=100&limit=100&page=",
        lambda n: {"name": f"v{n}"},
        lambda n: f"v{n}",
        id="tags",
    ),
]


@pytest.mark.parametrize("method, args, path, sent, returned", PAGED)
@pytest.mark.parametrize(
    "sizes",
    [
        pytest.param([100, 100, 3, 0], id="two-full-and-a-rest"),
        pytest.param([100, 100, 0], id="exactly-full-last-page"),
        pytest.param([3, 0], id="one-short-page"),
        pytest.param([0], id="empty"),
    ],
)
def test_pages_are_read_until_an_empty_page(
    server, client, method, args, path, sent, returned, sizes
):
    start = 0
    for size in sizes:
        server.answer([sent(n) for n in range(start, start + size)])
        start += size
    assert getattr(client, method)(*args) == [returned(n) for n in range(start)]
    assert server.paths == [f"{path}{page}" for page in range(1, len(sizes) + 1)]


def test_a_comment_without_a_body_has_an_empty_one(server, client):
    server.answer([{"id": 1, "body": None}, {"id": 2}])
    server.answer([])
    assert client.list_comments(7) == [Comment(1, ""), Comment(2, "")]


def test_a_renamed_file_counts_under_both_paths(server, client):
    server.answer(
        [
            {"filename": "new.txt", "status": "renamed", "previous_filename": "old.txt"},
            {"filename": "copy.txt", "status": "copied", "previous_filename": "source.txt"},
            {"filename": "bare.txt", "status": "renamed"},
        ]
    )
    server.answer([])
    assert client.list_pr_files(7) == ["new.txt", "old.txt", "copy.txt", "bare.txt"]


def test_list_labels_reads_until_an_empty_page(server, client):
    server.answer([{"name": f"label-{n}"} for n in range(100)])
    server.answer([])
    assert client.list_labels(7) == [f"label-{n}" for n in range(100)]
    path = f"{REPO}/issues/7/labels?per_page=100&limit=100&page="
    assert server.paths == [f"{path}1", f"{path}2"]


def test_list_commit_pulls_reads_until_an_empty_page(server, client):
    pulls = [{"number": n} for n in range(100)]
    server.answer(pulls)
    server.answer([])
    assert client.list_commit_pulls("abc123") == pulls
    path = f"{REPO}/commits/abc123/pulls?per_page=100&limit=100&page="
    assert server.paths == [f"{path}1", f"{path}2"]


@pytest.mark.parametrize("method, arg", [("list_labels", 7), ("list_commit_pulls", "abc123")])
@pytest.mark.parametrize("answer, status", [([], 200), (None, 204)])
def test_an_empty_answer_is_an_empty_list(server, client, method, arg, answer, status):
    server.answer(answer, status=status)
    assert getattr(client, method)(arg) == []


# -- what is sent --------------------------------------------------------------


def test_a_get_has_the_api_headers_and_no_body(server, client):
    server.answer([])
    client.list_labels(7)
    (request,) = server.seen
    assert request.method == "GET"
    assert request.headers["Authorization"] == "Bearer tok"
    assert request.headers["Accept"] == "application/vnd.github+json"
    assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert request.headers["Content-Type"] is None
    assert request.headers["Content-Length"] is None
    assert request.body == b""


def _sent(server, method: str, path: str):
    """The JSON body of the only request, after checking where it went."""
    (request,) = server.seen
    assert (request.method, request.path) == (method, path)
    assert request.headers["Content-Type"] == "application/json"
    return request.json()


@pytest.mark.parametrize(
    "answer, body", [({"id": 5, "body": "stored"}, "stored"), ({"id": 5}, "hello")]
)
def test_create_comment(server, client, answer, body):
    server.answer(answer, status=201)
    assert client.create_comment(7, "hello") == Comment(5, body)
    assert _sent(server, "POST", f"{REPO}/issues/7/comments") == {"body": "hello"}


def test_update_comment_takes_an_empty_answer(server, client):
    server.answer(status=204)
    assert client.update_comment(5, "new") is None
    assert _sent(server, "PATCH", f"{REPO}/issues/comments/5") == {"body": "new"}


def test_add_labels(server, client):
    server.answer([])
    client.add_labels(7, ["one", "two"])
    assert _sent(server, "POST", f"{REPO}/issues/7/labels") == {"labels": ["one", "two"]}


@pytest.mark.parametrize(
    "extra, url",
    [({"html_url": "https://example.com/pr/9"}, "https://example.com/pr/9"), ({}, "")],
)
def test_create_pull_request(server, client, extra, url):
    server.answer({"number": 9, **extra}, status=201)
    pr = client.create_pull_request(head="topic", base="main", title="T", body="B")
    assert pr == PullRequest(9, "topic", "T", "B", url)
    assert _sent(server, "POST", f"{REPO}/pulls") == {
        "title": "T",
        "head": "topic",
        "base": "main",
        "body": "B",
    }


def test_update_pull_request(server, client):
    server.answer({})
    client.update_pull_request(9, title="T", body="B")
    assert _sent(server, "PATCH", f"{REPO}/pulls/9") == {"title": "T", "body": "B"}


@pytest.mark.parametrize(
    "options, extra",
    [
        ({}, {}),
        ({"prerelease": True}, {"prerelease": True}),
        ({"latest": False}, {"make_latest": "false"}),
        ({"prerelease": True, "latest": False}, {"prerelease": True, "make_latest": "false"}),
    ],
)
def test_create_release(server, client, options, extra):
    server.answer({"id": 1}, status=201)
    client.create_release("v1.0.0", "Name", "Notes", **options)
    assert _sent(server, "POST", f"{REPO}/releases") == {
        "tag_name": "v1.0.0",
        "name": "Name",
        "body": "Notes",
        **extra,
    }


# -- errors --------------------------------------------------------------------


def test_an_error_carries_the_status_and_the_answer(server, client):
    server.answer({"message": "Validation Failed"}, status=422)
    with pytest.raises(GitHubError) as caught:
        client.create_comment(7, "hello")
    assert caught.value.status == 422
    message = str(caught.value)
    # The reason phrase of a 422 differs between Python versions.
    assert message.startswith(f"POST {server.url}{REPO}/issues/7/comments failed: HTTP 422 ")
    assert message.endswith(' -- {"message": "Validation Failed"}')


@pytest.mark.parametrize(
    "data, length, detail",
    [
        pytest.param(b"<p>Bad gateway</p>\n", None, " -- <p>Bad gateway</p>", id="not-json"),
        pytest.param(b"\xff\xfe", None, " -- \ufffd\ufffd", id="not-utf-8"),
        pytest.param(b"", None, "", id="empty"),
        pytest.param(b"cut", 100, "", id="unreadable"),
    ],
)
def test_an_odd_error_body_still_gives_the_status(server, client, data, length, detail):
    server.answer(data, status=502, length=length)
    with pytest.raises(GitHubError) as caught:
        client.list_labels(7)
    assert caught.value.status == 502
    assert str(caught.value).endswith(f"failed: HTTP 502 Bad Gateway{detail}")


# -- read_file -----------------------------------------------------------------


def _file(data: bytes) -> dict:
    # GitHub wraps the base64 in lines.
    return {"content": base64.encodebytes(data).decode(), "encoding": "base64"}


def test_read_file_decodes_the_content(server, client):
    text = "blåbær ✓ 漢字\n" * 10
    server.answer(_file(text.encode()))
    assert client.read_file("owner/lib", "a.txt", "v1.0.0") == text
    assert server.paths == [f"{LIB}/contents/a.txt?ref=v1.0.0"]


def test_read_file_quotes_the_path_and_the_ref(server, client):
    server.answer(_file(b"x"))
    client.read_file("owner/lib", "some dir/a#1?.txt", "topic/a&b #2")
    assert server.paths == [
        f"{LIB}/contents/some%20dir/a%231%3F.txt?ref=topic/a%26b%20%232",
    ]


def test_read_file_is_none_for_a_missing_file(server, client):
    server.answer({"message": "Not Found"}, status=404)
    assert client.read_file("owner/lib", "a.txt", "main") is None


def test_read_file_raises_on_another_error(server, client):
    server.answer(status=500)
    with pytest.raises(GitHubError) as caught:
        client.read_file("owner/lib", "a.txt", "main")
    assert caught.value.status == 500


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param([{"name": "a.txt", "type": "file"}], id="directory"),
        pytest.param({"content": ""}, id="no-download-url"),
        pytest.param({"content": None, "download_url": None}, id="nulls"),
    ],
)
def test_read_file_is_none_without_a_file_to_read(server, client, answer):
    server.answer(answer)
    assert client.read_file("owner/lib", "a", "main") is None
    assert len(server.seen) == 1


@pytest.mark.parametrize("token, header", [("tok", "Bearer tok"), ("", None)])
def test_read_file_follows_the_download_url_for_empty_content(server, token, header):
    server.answer({"content": "", "download_url": f"{server.url}/raw/a.txt"})
    server.answer("blåbær\n".encode())
    client = RestGitHubClient(token, "owner/repo", api=server.url)
    assert client.read_file("owner/lib", "a.txt", "main") == "blåbær\n"
    assert server.paths == [f"{LIB}/contents/a.txt?ref=main", "/raw/a.txt"]
    assert [r.headers["Authorization"] for r in server.seen] == [header, header]


# -- release_by_tag ------------------------------------------------------------


@pytest.mark.parametrize(
    "extra, url, date",
    [
        (
            {"html_url": "https://example.com/r", "published_at": "2000-01-02T03:04:05Z"},
            "https://example.com/r",
            "2000-01-02T03:04:05Z",
        ),
        ({"published_at": ""}, None, None),
    ],
)
def test_release_by_tag_reads_the_release(server, client, extra, url, date):
    server.answer({"tag_name": "v1.0.0", **extra})
    assert client.release_by_tag("owner/lib", "v1.0.0") == Release("v1.0.0", url, date)
    assert server.paths == [f"{LIB}/releases/tags/v1.0.0"]


@pytest.mark.parametrize("answer, status", [({"message": "Not Found"}, 404), (None, 200)])
def test_release_by_tag_then_looks_for_a_bare_tag(server, client, answer, status):
    server.answer(answer, status=status)
    server.answer([{"name": f"v0.{n}.0"} for n in range(100)])
    server.answer([{"name": "v1.0.0"}])
    server.answer([])
    assert client.release_by_tag("owner/lib", "v1.0.0") == Release("v1.0.0")
    assert server.paths == [
        f"{LIB}/releases/tags/v1.0.0",
        f"{LIB}/tags?per_page=100&limit=100&page=1",
        f"{LIB}/tags?per_page=100&limit=100&page=2",
        f"{LIB}/tags?per_page=100&limit=100&page=3",
    ]


def test_release_by_tag_is_none_for_an_unknown_tag(server, client):
    server.answer(status=404)
    # Only the exact spelling counts.
    server.answer([{"name": "1.0.0"}, {"name": "v1.0.0-rc.1"}])
    server.answer([])
    assert client.release_by_tag("owner/lib", "v1.0.0") is None
    assert server.paths == [
        f"{LIB}/releases/tags/v1.0.0",
        f"{LIB}/tags?per_page=100&limit=100&page=1",
        f"{LIB}/tags?per_page=100&limit=100&page=2",
    ]


def test_release_by_tag_quotes_the_tag(server, client):
    server.answer({"tag_name": "a b#1"})
    client.release_by_tag("owner/lib", "a b#1")
    assert server.paths == [f"{LIB}/releases/tags/a%20b%231"]


def test_release_by_tag_raises_on_another_error(server, client):
    server.answer(status=500)
    with pytest.raises(GitHubError) as caught:
        client.release_by_tag("owner/lib", "v1.0.0")
    assert caught.value.status == 500
    assert len(server.seen) == 1
