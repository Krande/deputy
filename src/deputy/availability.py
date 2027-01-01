"""Availability gates for release-watch: is a released version actually usable yet?

A tag is not the same thing as a release you can pin. A conda package is built
and uploaded minutes to hours after its tag, and a container image is pushed by
a pipeline of its own. Pinning the version before either exists gives a lock
that cannot solve or an image that cannot pull. A target's ``available`` table
names what must exist first; while it does not, release-watch reports the target
as *waiting* rather than bumping it.

Two kinds of gate, both read anonymously unless a token is named:

* ``conda`` -- the version is on a conda channel, for every package listed.
  A channel is a URL (its ``<subdir>/repodata.json`` is read) or an anaconda.org
  channel name such as ``conda-forge`` (read through api.anaconda.org, because
  conda-forge's full repodata is hundreds of megabytes).
* ``image`` -- an OCI registry has a manifest for ``<ref>:<tag>``.

The same conda lookup doubles as a version *source* (``source = "conda"``): the
newest version on the channel, for upstreams whose releases are not readable as
GitHub releases.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Protocol

from .redirects import open_url

DEFAULT_SUBDIRS = ("noarch", "linux-64")
USER_AGENT = "deputy-release-watch"
ANACONDA_API = "https://api.anaconda.org"

# Every manifest media type a registry may answer a tag with: an image index
# (multi-arch), a single image, in OCI or Docker form.
_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class AvailabilityError(RuntimeError):
    """A gate could not be checked (network, auth, malformed answer)."""


class Availability(Protocol):
    def conda_versions(
        self, channel: str, package: str, subdirs: tuple[str, ...], token: str = ""
    ) -> dict[str, str | None]:
        """``{version: upload date (ISO 8601) or None}`` for ``package`` on ``channel``."""
        ...

    def image_exists(self, ref: str, tag: str, token: str = "") -> bool:
        """Whether the registry has a manifest for ``ref:tag``."""
        ...


def anaconda_channel_name(channel: str) -> str | None:
    """The anaconda.org channel a ``channel`` value names, or None for another host.

    ``conda-forge`` (a bare name) and ``https://conda.anaconda.org/conda-forge``
    are the same channel; both are read through the anaconda.org API.
    """
    if "://" not in channel:
        return channel.strip("/")
    parsed = urllib.parse.urlparse(channel)
    if parsed.netloc == "conda.anaconda.org":
        return parsed.path.strip("/").split("/")[0] or None
    return None


def split_registry(ref: str) -> tuple[str, str]:
    """``ghcr.io/o/app`` -> ``("ghcr.io", "o/app")``; Docker Hub names get its host.

    The first path component is a registry host when it looks like one (has a
    dot or a port, or is ``localhost``), as the Docker CLI decides it.
    """
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        host, repo = first, rest
    else:
        host, repo = "docker.io", ref
    if host in ("docker.io", "index.docker.io"):
        host = "registry-1.docker.io"
        if "/" not in repo:
            repo = f"library/{repo}"
    return host, repo


def parse_bearer_challenge(header: str) -> dict[str, str]:
    """The parameters of a ``WWW-Authenticate: Bearer k="v",...`` challenge."""
    if not header.lower().startswith("bearer "):
        return {}
    return dict(re.findall(r'(\w+)="([^"]*)"', header[len("bearer ") :]))


def _iso_from_ms(ms: object) -> str | None:
    if isinstance(ms, bool) or not isinstance(ms, int | float) or not (ms > 0):
        return None
    # repodata timestamps are milliseconds; very old records used seconds.
    seconds = ms / 1000 if ms > 1e11 else ms
    try:
        stamp = _dt.datetime.fromtimestamp(seconds, tz=_dt.UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_object(raw: bytes, source: str) -> dict:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AvailabilityError(f"{source}: invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise AvailabilityError(f"{source}: expected a JSON object, got {type(data).__name__}")
    return data


class HttpAvailability:
    """The real gates, over urllib. Repodata is cached per run (it is large)."""

    def __init__(self, timeout: float = 120.0) -> None:
        self._timeout = timeout
        self._repodata: dict[tuple[str, str], dict] = {}

    def _get(
        self, url: str, *, token: str = "", accept: str = "", method: str = "GET"
    ) -> tuple[int, bytes, dict[str, str]]:
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise AvailabilityError(f"{method} {url}: unsupported URL scheme")
        try:
            req = urllib.request.Request(url, method=method)
            req.add_header("User-Agent", USER_AGENT)
            if accept:
                req.add_header("Accept", accept)
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with open_url(req, timeout=self._timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            code, headers = exc.code, dict(exc.headers or {})
            with contextlib.suppress(Exception):
                exc.close()
            return code, b"", headers
        except (OSError, http.client.HTTPException, ValueError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            raise AvailabilityError(
                f"{method} {url}: {str(reason) or type(reason).__name__}"
            ) from exc

    # ── conda ────────────────────────────────────────────────────────────────
    def conda_versions(
        self, channel: str, package: str, subdirs: tuple[str, ...], token: str = ""
    ) -> dict[str, str | None]:
        name = anaconda_channel_name(channel)
        if name is not None:
            return self._anaconda_versions(name, package, subdirs, token)
        out: dict[str, str | None] = {}
        for subdir in subdirs:
            for record in self._channel_records(channel, subdir, token):
                if record.get("name") != package or "version" not in record:
                    continue
                date = _iso_from_ms(record.get("timestamp"))
                prev = out.get(record["version"])
                out[record["version"]] = max(filter(None, (prev, date)), default=None)
        return out

    def _channel_records(self, channel: str, subdir: str, token: str) -> list[dict]:
        key = (channel.rstrip("/"), subdir)
        if key not in self._repodata:
            url = f"{key[0]}/{subdir}/repodata.json"
            status, raw, _ = self._get(url, token=token)
            if status == 404:
                self._repodata[key] = {}
            elif status != 200:
                raise AvailabilityError(f"GET {url}: HTTP {status}")
            else:
                rd = _json_object(raw, f"GET {url}")
                for field in ("packages", "packages.conda"):
                    section = rd.get(field)
                    if section is not None and not isinstance(section, dict):
                        raise AvailabilityError(f"GET {url}: invalid {field} table")
                    for record in (section or {}).values():
                        if not isinstance(record, dict) or (
                            "version" in record
                            and (not isinstance(record["version"], str) or not record["version"])
                        ):
                            raise AvailabilityError(f"GET {url}: invalid package record")
                self._repodata[key] = rd
        rd = self._repodata[key]
        return [
            *(rd.get("packages") or {}).values(),
            *(rd.get("packages.conda") or {}).values(),
        ]

    def _anaconda_versions(
        self, channel: str, package: str, subdirs: tuple[str, ...], token: str
    ) -> dict[str, str | None]:
        url = f"{ANACONDA_API}/package/{channel}/{urllib.parse.quote(package)}"
        status, raw, _ = self._get(url, token=token)
        if status == 404:
            return {}
        if status != 200:
            raise AvailabilityError(f"GET {url}: HTTP {status}")
        files = _json_object(raw, f"GET {url}").get("files")
        if files is None:
            files = []
        elif not isinstance(files, list):
            raise AvailabilityError(f"GET {url}: invalid files list")
        out: dict[str, str | None] = {}
        for f in files:
            if not isinstance(f, dict):
                raise AvailabilityError(f"GET {url}: invalid file entry")
            labels = f.get("labels")
            if labels is None:
                labels = ["main"]
            elif not isinstance(labels, list):
                raise AvailabilityError(f"GET {url}: invalid labels list")
            if "main" not in labels:
                continue  # a release candidate label is not the channel
            attrs = f.get("attrs")
            if attrs is not None and not isinstance(attrs, dict):
                raise AvailabilityError(f"GET {url}: invalid file attrs")
            if (attrs or {}).get("subdir") not in subdirs:
                continue
            version = f.get("version")
            if not isinstance(version, str) or not version:
                raise AvailabilityError(f"GET {url}: invalid file version")
            upload_time = f.get("upload_time")
            if upload_time is not None and not isinstance(upload_time, str):
                raise AvailabilityError(f"GET {url}: invalid upload_time")
            date = upload_time or None
            prev = out.get(version)
            out[version] = max(filter(None, (prev, date)), default=None)
        return out

    # ── OCI image ────────────────────────────────────────────────────────────
    def image_exists(self, ref: str, tag: str, token: str = "") -> bool:
        host, repo = split_registry(ref)
        url = f"https://{host}/v2/{repo}/manifests/{urllib.parse.quote(tag)}"
        status, _, headers = self._manifest(url, token)
        if status == 401 and not token:
            # Anonymous pull: the registry names a token service in its challenge.
            challenge = next(
                (
                    c
                    for k, v in headers.items()
                    if k.lower() == "www-authenticate" and (c := parse_bearer_challenge(v))
                ),
                {},
            )
            realm = challenge.pop("realm", None)
            if realm:
                challenge.setdefault("scope", f"repository:{repo}:pull")
                token_url = f"{realm}?{urllib.parse.urlencode(challenge)}"
                t_status, raw, _ = self._get(token_url)
                if t_status == 403:
                    return False
                if t_status != 200:
                    raise AvailabilityError(f"GET {token_url}: HTTP {t_status}")
                body = _json_object(raw, f"GET {token_url}")
                anon = body.get("token") or body.get("access_token")
                if not isinstance(anon, str) or not anon:
                    raise AvailabilityError(f"GET {token_url}: missing token")
                status, _, _ = self._manifest(url, anon)
        if status == 200:
            return True
        if status in (401, 403, 404):
            # A private image without a token is indistinguishable from a missing
            # one; both mean "cannot be pulled by this pipeline yet".
            return False
        raise AvailabilityError(f"HEAD {url}: HTTP {status}")

    def _manifest(self, url: str, token: str) -> tuple[int, bytes, dict[str, str]]:
        status, raw, headers = self._get(url, token=token, accept=_MANIFEST_ACCEPT, method="HEAD")
        if status == 405:  # a registry without HEAD on manifests
            status, raw, headers = self._get(url, token=token, accept=_MANIFEST_ACCEPT)
        return status, raw, headers
