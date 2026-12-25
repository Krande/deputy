"""GitHub REST adapter + the sticky-comment upsert.

``GitHubClient`` is a Protocol so tests can drop in an in-memory fake; the upsert
logic is written against the protocol and is fully unit-testable.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from .redirects import open_url, origin


@dataclass
class Comment:
    id: int
    body: str


@dataclass
class Release:
    tag_name: str
    # Where a person reads the release, and when it was published (ISO 8601).
    # Optional: a bare tag has neither, and release-watch reports them as null.
    url: str | None = None
    date: str | None = None


@dataclass
class PullRequest:
    number: int
    head: str
    title: str
    body: str
    url: str = ""


class GitHubError(RuntimeError):
    """An API call failed, carrying GitHub's own explanation.

    A bare `HTTPError` gives a status line and a stack inside urllib. The 422
    that motivated this says "No commits between main and <branch>" in its
    BODY, which names the real fault -- so the body travels with the error.

    `status` carries the HTTP code so callers can tell an expected outcome from
    a real failure. Without it they cannot: _request turns every HTTPError into
    a GitHubError, so an `except urllib.error.HTTPError` in a caller is dead
    code that never runs. It is None when no complete answer came: a refused
    connection, a timeout.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubClient(Protocol):
    def list_comments(self, issue: int) -> list[Comment]: ...
    def create_comment(self, issue: int, body: str) -> Comment: ...
    def update_comment(self, comment_id: int, body: str) -> None: ...
    def ensure_label(self, name: str, color: str) -> None: ...
    def list_labels(self, issue: int) -> list[str]: ...
    def add_labels(self, issue: int, labels: list[str]) -> None: ...
    def remove_label(self, issue: int, name: str) -> None: ...
    # release-watch: query an upstream repo, find/open a bump PR on this repo.
    def latest_release(self, repo: str) -> Release | None: ...
    def list_tags(self, repo: str) -> list[str]: ...
    def find_open_pr(self, head: str) -> PullRequest | None: ...
    def create_pull_request(
        self, *, head: str, base: str, title: str, body: str
    ) -> PullRequest: ...
    def update_pull_request(self, number: int, *, title: str, body: str) -> None: ...
    # release-watch: a specific upstream release, and a file at an upstream ref.
    def release_by_tag(self, repo: str, tag: str) -> Release | None: ...
    def read_file(self, repo: str, path: str, ref: str) -> str | None: ...
    # [[release.packages]]: which files a PR touches, and a Release per package tag.
    def list_pr_files(self, number: int) -> list[str]: ...
    def create_release(
        self, tag: str, name: str, body: str, *, prerelease: bool = False, latest: bool = True
    ) -> None: ...
    # tag-on-merge re-run: was the Release of an existing tag ever created?
    def has_release(self, tag: str) -> bool: ...
    # tag-on-merge on `push`: the PR(s) a commit belongs to (raw REST objects).
    def list_commit_pulls(self, sha: str) -> list[dict]: ...


class RestGitHubClient:
    """Minimal REST client over urllib (no third-party deps).

    ``timeout`` is how many seconds a request may wait for the server at a time:
    to connect, and for each piece of the answer.
    """

    def __init__(
        self,
        token: str,
        repo: str,
        api: str = "https://api.github.com",
        timeout: float = 30.0,
    ) -> None:
        self._token = token
        self._repo = repo
        self._api = api.rstrip("/")
        self._timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None, repo: str | None = None):
        url = f"{self._api}/repos/{repo or self._repo}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        # No token means an anonymous read (e.g. a public upstream's releases).
        # An empty "Bearer " is not anonymous: GitHub answers it with a 401.
        if self._token:
            req.add_header("Authorization", f"Bearer {self._token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        raw = self._send(req, url)
        return json.loads(raw) if raw else None

    def _send(self, req: urllib.request.Request, name: str) -> bytes:
        """The body of the answer to ``req``; any failure is a GitHubError about ``name``."""
        method = req.get_method()
        try:
            with open_url(req, timeout=self._timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            # GitHub says WHY in the body, and a bare HTTPError throws it away.
            # A 422 from create_pull_request is "No commits between main and
            # <branch>" or "head sha can't be blank" -- both of which name the
            # real problem (the branch never reached the remote), where the
            # status line alone sends the reader to urllib's stack instead.
            detail = ""
            # The body is a courtesy, not the error. If it cannot be read the
            # status line still has to get out.
            with contextlib.suppress(Exception):
                detail = (exc.read() or b"").decode("utf-8", "replace").strip()
            raise GitHubError(
                f"{method} {name} failed: HTTP {exc.code} {exc.reason}"
                + (f" -- {detail}" if detail else ""),
                status=exc.code,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            # urllib wraps only what fails before the answer starts in a URLError.
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            raise GitHubError(
                f"{method} {name} failed: {str(reason) or type(reason).__name__}"
            ) from exc

    def _list(self, path: str, repo: str | None = None) -> Iterator[dict]:
        """The entries of a paged list, asking for the next page only when needed.

        A short page does not prove the end, because a server may cap the page below
        the size asked for: only an empty one does. A server that does not page the
        list answers every page with all of it, so a page equal to the one before
        ends it too.
        """
        # per_page is GitHub's page size, limit is Forgejo's; each ignores the other.
        query = f"{'&' if '?' in path else '?'}per_page=100&limit=100"
        previous = None
        page = 1
        while True:
            batch = self._request("GET", f"{path}{query}&page={page}", repo=repo)
            if not batch or batch == previous:
                return
            yield from batch
            previous = batch
            page += 1

    def list_comments(self, issue: int) -> list[Comment]:
        comments = self._list(f"/issues/{issue}/comments")
        return [Comment(c["id"], c.get("body") or "") for c in comments]

    def create_comment(self, issue: int, body: str) -> Comment:
        res = self._request("POST", f"/issues/{issue}/comments", {"body": body})
        return Comment(res["id"], res.get("body") or body)

    def update_comment(self, comment_id: int, body: str) -> None:
        self._request("PATCH", f"/issues/comments/{comment_id}", {"body": body})

    def ensure_label(self, name: str, color: str) -> None:
        try:
            self._request("POST", "/labels", {"name": name, "color": color})
        except GitHubError as exc:
            # NOT urllib.error.HTTPError: _request wraps every HTTPError into a
            # GitHubError, so catching the former never fired and the first repo
            # that already had these labels failed every single PR review.
            if exc.status == 422:  # already exists — refresh its colour
                self._request("PATCH", f"/labels/{urllib.parse.quote(name)}", {"color": color})
            else:
                raise

    def list_labels(self, issue: int) -> list[str]:
        """The labels on an issue/PR *right now*.

        Deliberately a live read. The webhook payload also carries a label list,
        but it is a snapshot taken when the event fired — so a label added in the
        seconds afterwards can never appear in it, however long the job takes to
        start. See ``flows.pr_review``.
        """
        return [item["name"] for item in self._list(f"/issues/{issue}/labels")]

    def add_labels(self, issue: int, labels: list[str]) -> None:
        self._request("POST", f"/issues/{issue}/labels", {"labels": labels})

    def remove_label(self, issue: int, name: str) -> None:
        """Take one label off an issue/PR. A label that is already gone is fine.

        404 is the normal outcome of a race (a human removed it between the
        event payload being written and this call), not an error worth failing
        the review over.
        """
        try:
            self._request("DELETE", f"/issues/{issue}/labels/{urllib.parse.quote(name)}")
        except GitHubError as exc:
            # Same dead-handler bug as ensure_label: this caught a type _request
            # never raises, so the 404 tolerance documented above never applied.
            if exc.status != 404:
                raise

    def list_pr_files(self, number: int) -> list[str]:
        """Paths of the files a PR changes (paginated; GitHub caps the list at 3000).

        A renamed file counts under both its paths: it changed the place it left too.
        """
        files: list[str] = []
        for f in self._list(f"/pulls/{number}/files"):
            files.append(f["filename"])
            if f.get("status") == "renamed" and f.get("previous_filename"):
                files.append(f["previous_filename"])
        return files

    def create_release(
        self, tag: str, name: str, body: str, *, prerelease: bool = False, latest: bool = True
    ) -> None:
        """Publish a GitHub Release for an existing ``tag``.

        GitHub marks a new Release as the latest one whatever its version is, so a
        Release made afterwards for an older tag has to say ``latest=False``.
        """
        payload: dict = {"tag_name": tag, "name": name, "body": body}
        if prerelease:
            payload["prerelease"] = True
        if not latest:
            payload["make_latest"] = "false"
        self._request("POST", "/releases", payload)

    def has_release(self, tag: str) -> bool:
        """Whether ``tag`` has a published Release. Any error but a 404 raises."""
        try:
            self._request("GET", f"/releases/tags/{urllib.parse.quote(tag)}")
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def list_commit_pulls(self, sha: str) -> list[dict]:
        """The pull requests associated with commit ``sha`` (``/commits/{sha}/pulls``).

        For a commit on the default branch GitHub lists the merged PR that
        introduced it; open PRs whose head contains it can appear too, which is
        why the caller matches on ``merge_commit_sha``. Returned as the raw REST
        objects -- they carry the title, labels, ``merged_at`` and
        ``merge_commit_sha`` tag-on-merge reads.
        """
        return list(self._list(f"/commits/{urllib.parse.quote(sha)}/pulls"))

    def latest_release(self, repo: str) -> Release | None:
        """Latest published GitHub Release of ``repo`` (owner/name), or None."""
        try:
            res = self._request("GET", "/releases/latest", repo=repo)
        except GitHubError as exc:
            # Same dead-handler bug as ensure_label: catching urllib's HTTPError
            # never fired, so an upstream with only tags crashed the run instead
            # of falling back to them.
            if exc.status == 404:  # no releases published yet
                return None
            raise
        return _release(res)

    def release_by_tag(self, repo: str, tag: str) -> Release | None:
        """The release of ``repo`` for ``tag``; a tag without a release still counts.

        ``None`` only when the tag does not exist at all. A tag that was pushed but
        never published as a Release is a real version all the same, so it comes
        back as a ``Release`` without a url or date rather than as ``None``.
        """
        try:
            res = self._request("GET", f"/releases/tags/{urllib.parse.quote(tag)}", repo=repo)
        except GitHubError as exc:
            if exc.status != 404:
                raise
        else:
            if res:
                return _release(res)
        if tag in self.list_tags(repo):
            return Release(tag)
        return None

    def read_file(self, repo: str, path: str, ref: str) -> str | None:
        """Text of ``path`` in ``repo`` at ``ref`` (a tag, branch or sha), or None.

        Uses the contents API, which GitHub and Forgejo/Gitea both serve, and
        decodes its base64 body. GitHub leaves ``content`` empty above 1 MB; the
        ``download_url`` it returns then serves the raw bytes. That can be on another
        host, which is not sent the token.
        """
        quoted = urllib.parse.quote(path)
        try:
            res = self._request(
                "GET", f"/contents/{quoted}?ref={urllib.parse.quote(ref)}", repo=repo
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(res, dict):
            return None  # a directory listing, not a file
        content = res.get("content") or ""
        if content:
            return base64.b64decode(content).decode("utf-8")
        url = res.get("download_url")
        if not url:
            return None
        req = urllib.request.Request(url)
        # The query stays out of an error message: it can hold a token of the link's own.
        name = url.partition("?")[0]
        if self._token:
            if origin(url) == origin(self._api):
                req.add_header("Authorization", f"Bearer {self._token}")
            else:
                name += " (sent without the token: not the API's origin)"
        return self._send(req, name).decode("utf-8")

    def list_tags(self, repo: str) -> list[str]:
        """All tag names of ``repo`` (paginated), newest-API-order preserved."""
        return [t["name"] for t in self._list("/tags", repo)]

    def find_open_pr(self, head: str) -> PullRequest | None:
        """The open PR whose head branch is ``head`` on this repo, or None.

        GitHub narrows the list server-side with ``head=owner:branch``. Forgejo and
        Gitea ignore that filter and return every open PR, and trusting the first
        result there "updates" whichever unrelated PR happens to be newest. So the
        head branch (and repo, to skip a fork's same-named branch) is matched here,
        on every page.
        """
        owner = self._repo.split("/")[0]
        for pr in self._list(f"/pulls?state=open&head={owner}:{urllib.parse.quote(head)}"):
            pr_head = pr.get("head") or {}
            head_repo = (pr_head.get("repo") or {}).get("full_name")
            if pr_head.get("ref") != head:
                continue
            if head_repo and head_repo.lower() != self._repo.lower():
                continue
            return PullRequest(
                pr["number"],
                head,
                pr.get("title") or "",
                pr.get("body") or "",
                pr.get("html_url") or "",
            )
        return None

    def create_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        res = self._request(
            "POST", "/pulls", {"title": title, "head": head, "base": base, "body": body}
        )
        return PullRequest(res["number"], head, title, body, res.get("html_url") or "")

    def update_pull_request(self, number: int, *, title: str, body: str) -> None:
        self._request("PATCH", f"/pulls/{number}", {"title": title, "body": body})


def _release(res: dict | None) -> Release | None:
    if not res:
        return None
    return Release(res["tag_name"], url=res.get("html_url"), date=res.get("published_at") or None)


def upsert_sticky_comment(client: GitHubClient, issue: int, marker: str, body: str) -> int:
    """Update the single comment containing ``marker``, or create it. Returns id."""
    for comment in client.list_comments(issue):
        if marker in comment.body:
            client.update_comment(comment.id, body)
            return comment.id
    return client.create_comment(issue, body).id
