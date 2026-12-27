"""In-memory fakes standing in for GitHub + the Actions event payload."""

from __future__ import annotations

import subprocess

from deputy.github import Comment, GitHubError, PullRequest, Release


class FakeGitHubClient:
    """Records comment/label/PR calls in memory; satisfies the GitHubClient protocol."""

    def __init__(self) -> None:
        self.comments: list[Comment] = []
        self.ensured_labels: list[tuple[str, str]] = []
        self.added_labels: list[str] = []
        self.removed_labels: list[str] = []
        # Live label state per issue, so a test can replay a real sequence of
        # events (label -> review -> label -> review) instead of one snapshot.
        self.labels: dict[int, list[str]] = {}
        self._next_id = 0
        # release-watch fixtures: upstream repo -> latest release tag / tag list,
        # and the PRs this client has opened on the consumer repo.
        self.releases: dict[str, str] = {}
        self.tags: dict[str, list[str]] = {}
        self.pulls: list[PullRequest] = []
        self._next_pr = 100
        # A bare repository standing in for the PR's remote. When set, a PR from a
        # branch it does not have is refused, the way the API answers it.
        self.origin: str | None = None
        # Release metadata by (repo, tag), and upstream files by (repo, ref, path).
        self.release_meta: dict[tuple[str, str], Release] = {}
        self.files: dict[tuple[str, str, str], str] = {}
        # [[release.packages]]: files per PR, and the Releases deputy created.
        self.pr_files: dict[int, list[str]] = {}
        self.created_releases: list[tuple[str, str, str]] = []
        self.release_options: list[dict] = []
        # tag-on-merge on push: commit sha -> REST pull-request objects, and
        # every sha looked up (so a test can tell the guard made no API call).
        self.commit_pulls: dict[str, list[dict]] = {}
        self.commit_pull_lookups: list[str] = []
        # A fork PR under `pull_request`: every write is refused with a 403,
        # the way GitHub answers a read-only GITHUB_TOKEN.
        self.read_only = False
        self.refused_writes = 0

    def _refuse_if_read_only(self) -> None:
        if self.read_only:
            self.refused_writes += 1
            raise GitHubError(
                "POST .../issues failed: HTTP 403 Forbidden -- "
                "Resource not accessible by integration",
                status=403,
            )

    def list_comments(self, issue: int) -> list[Comment]:
        return list(self.comments)

    def create_comment(self, issue: int, body: str) -> Comment:
        self._refuse_if_read_only()
        self._next_id += 1
        comment = Comment(self._next_id, body)
        self.comments.append(comment)
        return comment

    def update_comment(self, comment_id: int, body: str) -> None:
        self._refuse_if_read_only()
        for i, comment in enumerate(self.comments):
            if comment.id == comment_id:
                self.comments[i] = Comment(comment_id, body)
                return
        raise KeyError(comment_id)

    def ensure_label(self, name: str, color: str) -> None:
        self._refuse_if_read_only()
        self.ensured_labels.append((name, color))

    def list_labels(self, issue: int) -> list[str]:
        """The live label state, which a test may set independently of the payload.

        Divergence between the two is the point: it is what reproduces a label
        applied in the seconds after the event fired.
        """
        return list(self.labels.get(issue, []))

    def add_labels(self, issue: int, labels: list[str]) -> None:
        self._refuse_if_read_only()
        self.added_labels.extend(labels)
        current = self.labels.setdefault(issue, [])
        current.extend(name for name in labels if name not in current)

    def remove_label(self, issue: int, name: str) -> None:
        self._refuse_if_read_only()
        self.removed_labels.append(name)
        current = self.labels.setdefault(issue, [])
        if name in current:
            current.remove(name)

    # ── release-watch surface ────────────────────────────────────────────────
    def latest_release(self, repo: str) -> Release | None:
        tag = self.releases.get(repo)
        if not tag:
            return None
        return self.release_meta.get((repo, tag)) or Release(tag)

    def release_by_tag(self, repo: str, tag: str) -> Release | None:
        if (repo, tag) in self.release_meta:
            return self.release_meta[(repo, tag)]
        if tag == self.releases.get(repo) or tag in self.tags.get(repo, []):
            return Release(tag)
        return None

    def read_file(self, repo: str, path: str, ref: str) -> str | None:
        return self.files.get((repo, ref, path))

    def list_tags(self, repo: str) -> list[str]:
        return list(self.tags.get(repo, []))

    def find_open_pr(self, head: str) -> PullRequest | None:
        for pr in self.pulls:
            if pr.head == head:
                return pr
        return None

    def create_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        if self.origin is not None and not self._origin_has(head):
            raise GitHubError(
                "POST .../pulls failed: HTTP 422 Unprocessable Entity -- "
                "Validation Failed: head invalid",
                status=422,
            )
        self._next_pr += 1
        pr = PullRequest(
            self._next_pr, head, title, body, f"https://forge.test/pull/{self._next_pr}"
        )
        self.pulls.append(pr)
        return pr

    def _origin_has(self, branch: str) -> bool:
        ref = f"refs/heads/{branch}"
        found = subprocess.run(
            ["git", "-C", str(self.origin), "show-ref", "--verify", "--quiet", ref], check=False
        )
        return found.returncode == 0

    def update_pull_request(self, number: int, *, title: str, body: str) -> None:
        for i, pr in enumerate(self.pulls):
            if pr.number == number:
                self.pulls[i] = PullRequest(number, pr.head, title, body, pr.url)
                return
        raise KeyError(number)

    # ── [[release.packages]] surface ─────────────────────────────────────────
    def list_pr_files(self, number: int) -> list[str]:
        return list(self.pr_files.get(number, []))

    def create_release(
        self, tag: str, name: str, body: str, *, prerelease: bool = False, latest: bool = True
    ) -> None:
        self.created_releases.append((tag, name, body))
        self.release_options.append({"prerelease": prerelease, "latest": latest})

    def has_release(self, tag: str) -> bool:
        return any(created[0] == tag for created in self.created_releases)

    # ── tag-on-merge on push ─────────────────────────────────────────────────
    def list_commit_pulls(self, sha: str) -> list[dict]:
        self.commit_pull_lookups.append(sha)
        return list(self.commit_pulls.get(sha, []))


def push_event(
    *,
    sha: str = "a" * 40,
    author: str = "Some Dev",
    email: str = "dev@example.com",
    message: str = "feat: something (#7)",
    ref: str = "refs/heads/main",
) -> dict:
    """Build a minimal `push` event payload."""
    return {
        "ref": ref,
        "before": "b" * 40,
        "after": sha,
        "deleted": False,
        "head_commit": {
            "id": sha,
            "message": message,
            "author": {"name": author, "email": email},
        },
    }


def api_pr(
    *,
    number: int = 7,
    title: str = "feat: something",
    labels: list[str] | None = None,
    merge_commit_sha: str = "a" * 40,
    merged: bool = True,
) -> dict:
    """A REST pull-request object as `GET /commits/{sha}/pulls` returns it."""
    return {
        "number": number,
        "title": title,
        "labels": [{"name": name} for name in (labels or [])],
        "merged_at": "2026-12-03T09:08:00Z" if merged else None,
        "merge_commit_sha": merge_commit_sha,
        "base": {"ref": "main"},
        "html_url": f"https://github.com/o/r/pull/{number}",
    }


def pr_event(
    *,
    title: str = "feat: something",
    labels: list[str] | None = None,
    merged: bool = False,
    number: int = 7,
    base_ref: str = "main",
    merge_commit_sha: str = "",
) -> dict:
    """Build a minimal `pull_request` event payload."""
    return {
        "pull_request": {
            "number": number,
            "title": title,
            "merged": merged,
            "labels": [{"name": name} for name in (labels or [])],
            "base": {"ref": base_ref},
            "merge_commit_sha": merge_commit_sha,
            "html_url": f"https://github.com/o/r/pull/{number}",
        }
    }


class OutputRecorder:
    """Stand-in for actions_io.set_output that records into a dict."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def __call__(self, name: str, value: str) -> None:
        self.values[name] = value


class FakeAvailability:
    """In-memory conda channels and registry tags for the availability gates."""

    def __init__(self) -> None:
        # (channel, package) -> {version: upload date or None}
        self.conda: dict[tuple[str, str], dict[str, str | None]] = {}
        # image refs "<ref>:<tag>" that exist
        self.images: set[str] = set()
        self.conda_calls: list[tuple[str, str, tuple[str, ...], str]] = []
        self.image_calls: list[tuple[str, str, str]] = []

    def publish(self, channel: str, package: str, *versions: str, date: str | None = None) -> None:
        bucket = self.conda.setdefault((channel, package), {})
        for v in versions:
            bucket[v] = date

    def conda_versions(
        self, channel: str, package: str, subdirs: tuple[str, ...], token: str = ""
    ) -> dict[str, str | None]:
        self.conda_calls.append((channel, package, subdirs, token))
        return dict(self.conda.get((channel, package), {}))

    def image_exists(self, ref: str, tag: str, token: str = "") -> bool:
        self.image_calls.append((ref, tag, token))
        return f"{ref}:{tag}" in self.images
