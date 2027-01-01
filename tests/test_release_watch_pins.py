"""release-watch: which upstream versions count, and which pins a bump rewrites.

The same rules hold for the per-target flow and for the plan/apply engine, so most
tests here run through both.
"""

from __future__ import annotations

import pytest

from deputy.flows import release_watch
from deputy.release_watch import is_prerelease, pick_latest_tag, replace_pinned
from deputy.release_watch_plan import ReleaseWatchEngine, run_units, unit_for_target
from fakes import FakeAvailability, FakeGitHubClient

REPO = "owner/lib-a"
PATTERN = r"lib-a==(\S+)"
IMAGE = "registry.example/owner/lib-a"
CHANNEL = "https://conda.example/main"


class Result:
    def __init__(self, rc, files, client, commits, log):
        self.rc, self.files, self.client = rc, files, client
        self.commits, self.log = commits, log

    @property
    def untouched(self) -> bool:
        return self.rc == 0 and not self.commits and not self.client.pulls


def _client(tags=(), release=None):
    client = FakeGitHubClient()
    client.tags[REPO] = list(tags)
    if release:
        client.releases[REPO] = release
    return client


def _target(files, **over):
    return {"name": "lib-a", "repo": REPO, "files": list(files), "pattern": PATTERN, **over}


def _plain(target, client, files):
    files, commits = dict(files), []
    rc = release_watch(
        [target],
        client,
        repo_dir=".",
        reader=files.__getitem__,
        writer=files.__setitem__,
        commit_fn=lambda cwd, branch, paths, message, **kw: commits.append(message),
        restore_fn=lambda cwd, paths: None,
    )
    return rc, files, commits


def _engine(target, client, files, tmp_path, pins=None, availability=None):
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    commits, log = [], []
    engine = ReleaseWatchEngine(
        {target["name"]: target},
        client,
        availability=availability,
        repo_dir=str(tmp_path),
        pins=pins,
        changed_files=lambda d: set(),
        restore=lambda d, paths: None,
        commit_fn=lambda cwd, branch, paths, message, **kw: commits.append(message),
        log=log.append,
        env={},
    )
    rc, _ = run_units([unit_for_target(target)], engine)
    after = {name: (tmp_path / name).read_text(encoding="utf-8") for name in files}
    return Result(rc, after, client, commits, "\n".join(log))


@pytest.fixture(params=["plain", "engine"])
def bump(request, tmp_path, capsys):
    """Run one pattern target over ``files`` ({name: text}) through either flow."""

    def run(files, client, **over):
        target = _target(files, **over)
        if request.param == "engine":
            return _engine(target, client, files, tmp_path)
        rc, after, commits = _plain(target, client, files)
        return Result(rc, after, client, commits, capsys.readouterr().out)

    return run


# -- the rules -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2.0.0-rc1", True),
        ("v2.0.0-rc.1", True),
        ("2.0.0", False),
        ("2.0.0+b1", False),
        # not versions to the parser
        ("2.0.0rc1", False),
        ("latest", False),
        (None, False),
    ],
)
def test_is_prerelease(version, expected):
    assert is_prerelease(version) is expected


def test_pick_latest_tag_counts_prereleases_only_for_a_prerelease_pin():
    tags = ["v1.0.0", "v2.0.0-rc1", "2.0.0rc2"]
    assert pick_latest_tag(tags) == "v1.0.0"
    assert pick_latest_tag(tags, "1.0.0") == "v1.0.0"
    assert pick_latest_tag(tags, "1.0.0-rc1") == "v2.0.0-rc1"
    assert pick_latest_tag(["v2.0.0-rc1"], "1.0.0") is None


def test_replace_pinned_only_older_keeps_the_other_matches_as_written():
    text = "x v3.0.0\nx v1.0.0\nx 2.0\nx 1.5.0\n"
    assert replace_pinned(text, r"x (\S+)", "2.0.0", only_older=True) == (
        "x v3.0.0\nx 2.0.0\nx 2.0\nx 2.0.0\n",
        2,
    )


# -- pre-release tags ------------------------------------------------------------


def test_stable_pin_moves_to_the_highest_stable_tag(bump):
    client = _client(["v1.0.0", "v1.1.0", "v2.0.0-rc1"])
    res = bump({"a.txt": "lib-a==1.0.0\n"}, client)
    assert res.rc == 0
    assert res.files == {"a.txt": "lib-a==1.1.0\n"}


def test_stable_pin_is_up_to_date_below_a_prerelease_tag(bump):
    res = bump({"a.txt": "lib-a==1.0.0\n"}, _client(["v1.0.0", "v2.0.0-rc1"]))
    assert res.untouched
    assert res.files == {"a.txt": "lib-a==1.0.0\n"}


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2"], "2.0.0-rc2"),
        (["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2", "v2.0.0"], "2.0.0"),
    ],
)
def test_prerelease_pin_moves_to_a_newer_prerelease_or_the_final_version(bump, tags, expected):
    res = bump({"a.txt": "lib-a==2.0.0-rc1\n"}, _client(tags))
    assert res.rc == 0
    assert res.files == {"a.txt": f"lib-a=={expected}\n"}


def test_only_prerelease_tags_are_skipped_with_the_reason(bump):
    res = bump({"a.txt": "lib-a==1.0.0\n"}, _client(["v2.0.0-rc1", "v2.0.0-rc2"]))
    assert res.untouched
    assert "pre-releases are skipped" in res.log


def test_the_oldest_pin_decides_whether_prereleases_count(bump):
    text = "lib-a==2.0.0-rc1\nlib-a==1.0.0\n"
    res = bump({"a.txt": text}, _client(["v1.0.0", "v2.0.0-rc2"]))
    assert res.untouched
    assert res.files == {"a.txt": text}


def test_a_prerelease_the_forge_calls_latest_still_counts(bump):
    res = bump({"a.txt": "lib-a==1.0.0\n"}, _client(["v1.0.0"], release="v2.0.0-rc1"))
    assert res.files == {"a.txt": "lib-a==2.0.0-rc1\n"}


@pytest.mark.parametrize(
    ("pin", "tags", "release", "expected"),
    [
        ("2.0.0-rc1", ["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2"], "v1.0.0", "2.0.0-rc2"),
        ("2.0.0-rc1", ["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2", "v2.0.0"], "v2.0.0", "2.0.0"),
        ("1.0.0", ["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2"], "v1.0.0", "1.0.0"),
    ],
)
def test_prerelease_pin_moves_past_an_older_stable_release(bump, pin, tags, release, expected):
    res = bump({"a.txt": f"lib-a=={pin}\n"}, _client(tags, release=release))
    assert res.rc == 0
    assert res.files == {"a.txt": f"lib-a=={expected}\n"}


def test_prerelease_pin_with_stable_release_reads_prerelease_metadata_over_http(
    tmp_path, monkeypatch
):
    import http.server
    import json
    import threading

    from deputy.github import RestGitHubClient

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    answers = {
        "/repos/owner/lib-a/releases/latest": {
            "tag_name": "v1.0.0",
            "html_url": "https://forge.test/r/v1.0.0",
            "published_at": "2026-01-01T00:00:00Z",
        },
        "/repos/owner/lib-a/tags?per_page=100&limit=100&page=1": [
            {"name": "v2.0.0-rc.2"},
            {"name": "v2.0.0-rc.1"},
            {"name": "v1.0.0"},
        ],
        "/repos/owner/lib-a/tags?per_page=100&limit=100&page=2": [],
        "/repos/owner/lib-a/releases/tags/v2.0.0-rc.2": {
            "tag_name": "v2.0.0-rc.2",
            "prerelease": True,
            "html_url": "https://forge.test/r/v2.0.0-rc.2",
            "published_at": "2026-06-01T00:00:00Z",
        },
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(answers[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        (tmp_path / "a.txt").write_text("lib-a==2.0.0-rc.1\n", encoding="utf-8")
        target = _target(["a.txt"])
        upstream = RestGitHubClient(
            "", "owner/consumer", api=f"http://127.0.0.1:{server.server_port}"
        )
        engine = ReleaseWatchEngine(
            {"lib-a": target},
            FakeGitHubClient(),
            upstream_client=upstream,
            repo_dir=str(tmp_path),
            mode="dry-run",
            log=lambda _: None,
            env={},
        )
        rc, report = run_units([unit_for_target(target)], engine)
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    (resolved,) = report["units"][0]["targets"]
    assert resolved["status"] == "ok"
    assert resolved["to"] == "2.0.0-rc.2"
    assert resolved["tag"] == "v2.0.0-rc.2"
    assert resolved["url"] == "https://forge.test/r/v2.0.0-rc.2"
    assert resolved["date"] == "2026-06-01T00:00:00Z"


def test_prerelease_pin_with_stable_release_accepts_bare_prerelease_tag_over_http(
    tmp_path, monkeypatch
):
    import http.server
    import json
    import threading

    from deputy.github import RestGitHubClient

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    answers = {
        "/repos/owner/lib-a/releases/latest": (200, {"tag_name": "v1.0.0"}),
        "/repos/owner/lib-a/tags?per_page=100&limit=100&page=1": (
            200,
            [{"name": "v2.0.0-rc.2"}, {"name": "v2.0.0-rc.1"}, {"name": "v1.0.0"}],
        ),
        "/repos/owner/lib-a/tags?per_page=100&limit=100&page=2": (200, []),
        "/repos/owner/lib-a/releases/tags/v2.0.0-rc.2": (404, {"message": "Not Found"}),
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, payload = answers[self.path]
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        (tmp_path / "a.txt").write_text("lib-a==2.0.0-rc.1\n", encoding="utf-8")
        target = _target(["a.txt"])
        upstream = RestGitHubClient(
            "", "owner/consumer", api=f"http://127.0.0.1:{server.server_port}"
        )
        engine = ReleaseWatchEngine(
            {"lib-a": target},
            FakeGitHubClient(),
            upstream_client=upstream,
            repo_dir=str(tmp_path),
            mode="dry-run",
            log=lambda _: None,
            env={},
        )
        rc, report = run_units([unit_for_target(target)], engine)
    finally:
        server.shutdown()
        server.server_close()

    assert rc == 0
    (resolved,) = report["units"][0]["targets"]
    assert resolved["status"] == "ok"
    assert resolved["to"] == "2.0.0-rc.2"
    assert resolved["tag"] == "v2.0.0-rc.2"
    assert resolved["url"] is None
    assert resolved["date"] is None


# -- several matches -------------------------------------------------------------


def test_an_older_second_match_is_caught_up(bump):
    res = bump({"a.txt": "lib-a==2.0.0\nlib-a==1.0.0\n"}, _client(release="v2.0.0"))
    assert res.rc == 0
    assert res.files == {"a.txt": "lib-a==2.0.0\nlib-a==2.0.0\n"}
    assert len(res.commits) == len(res.client.pulls) == 1


def test_a_newer_match_is_never_lowered(bump):
    text = "lib-a==v3.0.0  # ahead\nlib-a==1.0.0\n"
    res = bump({"a.txt": text}, _client(release="v2.0.0"))
    assert res.rc == 0
    assert res.files == {"a.txt": "lib-a==v3.0.0  # ahead\nlib-a==2.0.0\n"}


def test_a_file_with_only_newer_matches_is_left_alone(bump):
    files = {"a.txt": "lib-a==3.0.0\n", "b.txt": "lib-a==1.0.0\n"}
    res = bump(files, _client(release="v2.0.0"))
    assert res.rc == 0
    assert res.files == {"a.txt": "lib-a==3.0.0\n", "b.txt": "lib-a==2.0.0\n"}
    # and the log does not claim it was rewritten
    assert not [ln for ln in res.log.splitlines() if "a.txt" in ln and "patched" in ln]
    assert "rewrote a.txt" not in res.log


def test_a_pattern_without_a_match_is_still_an_error(bump):
    files = {"a.txt": "lib-a==1.0.0\n", "b.txt": "other\n"}
    res = bump(files, _client(release="v2.0.0"))
    assert res.rc == 1
    assert res.files == files
    assert "did not match anything in b.txt" in res.log


def test_plain_log_counts_what_was_patched_and_what_was_left(capsys):
    files = {"a.txt": "lib-a==3.0.0\nlib-a==1.5.0\nlib-a==1.0.0\n"}
    _plain(_target(files), _client(release="v2.0.0"), files)
    out = capsys.readouterr().out
    assert "patched 2 pin(s) in a.txt: 1.0.0 -> 2.0.0 (1 not older, left as is)\n" in out


# -- --pin -----------------------------------------------------------------------


def test_forced_downgrade_sets_every_match(tmp_path):
    files = {"a.txt": "lib-a==3.0.0\nlib-a==2.0.0\n"}
    client = _client(["v1.0.0", "v2.0.0", "v3.0.0"])
    res = _engine(_target(files), client, files, tmp_path, pins={"lib-a": "1.0.0"})
    assert res.rc == 0
    assert res.files == {"a.txt": "lib-a==1.0.0\nlib-a==1.0.0\n"}


def test_forced_version_between_the_pins_sets_every_match(tmp_path):
    files = {"a.txt": "lib-a==3.0.0\nlib-a==1.0.0\n"}
    client = _client(["v1.0.0", "v2.0.0", "v3.0.0"])
    res = _engine(_target(files), client, files, tmp_path, pins={"lib-a": "2.0.0"})
    assert res.files == {"a.txt": "lib-a==2.0.0\nlib-a==2.0.0\n"}


def test_forced_prerelease_is_set_over_a_stable_pin(tmp_path):
    files = {"a.txt": "lib-a==1.0.0\n"}
    client = _client(["v1.0.0", "v2.0.0-rc1"])
    res = _engine(_target(files), client, files, tmp_path, pins={"lib-a": "2.0.0-rc1"})
    assert res.files == {"a.txt": "lib-a==2.0.0-rc1\n"}


# -- source = "conda" ------------------------------------------------------------


@pytest.mark.parametrize(
    ("pin", "versions", "expected"),
    [
        ("1.0.0", ["1.0.0", "1.1.0", "2.0.0-rc1"], "1.1.0"),
        ("2.0.0-rc1", ["1.0.0", "2.0.0-rc1", "2.0.0-rc2"], "2.0.0-rc2"),
        ("2.0.0-rc1", ["2.0.0-rc1", "2.0.0-rc2", "2.0.0"], "2.0.0"),
        # Without a hyphen it is no version to the parser: never picked.
        ("1.0.0", ["1.0.0", "2.0.0rc1"], "1.0.0"),
        ("1.0.0-rc1", ["1.0.0-rc1", "2.0.0rc1"], "1.0.0-rc1"),
    ],
)
def test_conda_prereleases_count_only_for_a_prerelease_pin(tmp_path, pin, versions, expected):
    avail = FakeAvailability()
    avail.publish(CHANNEL, "lib-a", *versions)
    files = {"a.txt": f"lib-a=={pin}\n"}
    target = _target(
        files, source="conda", available={"conda": {"channel": CHANNEL, "package": "lib-a"}}
    )
    res = _engine(target, _client(), files, tmp_path, availability=avail)
    assert res.rc == 0
    assert res.files == {"a.txt": f"lib-a=={expected}\n"}


def test_conda_with_only_prereleases_says_why_it_is_skipped(tmp_path):
    avail = FakeAvailability()
    avail.publish(CHANNEL, "lib-a", "2.0.0-rc1")
    files = {"a.txt": "lib-a==1.0.0\n"}
    target = _target(
        files, source="conda", available={"conda": {"channel": CHANNEL, "package": "lib-a"}}
    )
    res = _engine(target, _client(), files, tmp_path, availability=avail)
    assert res.untouched
    assert "pre-releases are skipped" in res.log


# -- image targets ---------------------------------------------------------------


def _manifest(*images):
    rows = "".join(f"    - name: c{i}\n      image: {ref}\n" for i, ref in enumerate(images))
    return f"kind: Pod\nspec:\n  containers:\n{rows}"


def _bump_images(images, client, capsys, **over):
    files = {"pod.yaml": _manifest(*images)}
    target = {
        "name": "lib-a",
        "repo": REPO,
        "image": IMAGE,
        "file": "pod.yaml",
        "containers": [f"c{i}" for i in range(len(images))],
        **over,
    }
    rc, after, commits = _plain(target, client, files)
    return Result(rc, after, client, commits, capsys.readouterr().out)


@pytest.mark.parametrize(
    ("pin", "tags", "expected"),
    [
        ("1.0.0", ["v1.0.0", "v2.0.0-rc1"], "1.0.0"),
        ("1.0.0", ["v1.0.0", "v1.1.0", "v2.0.0-rc1"], "1.1.0"),
        ("2.0.0-rc1", ["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2"], "2.0.0-rc2"),
        ("2.0.0-rc1", ["v2.0.0-rc1", "v2.0.0-rc2", "v2.0.0"], "2.0.0"),
    ],
)
def test_image_prereleases_count_only_for_a_prerelease_pin(capsys, pin, tags, expected):
    res = _bump_images([f"{IMAGE}:{pin}"], _client(tags), capsys)
    assert res.rc == 0
    assert res.files == {"pod.yaml": _manifest(f"{IMAGE}:{expected}")}


def test_image_with_only_prerelease_tags_is_skipped_with_the_reason(capsys):
    res = _bump_images([f"{IMAGE}:1.0.0"], _client(["v2.0.0-rc1"]), capsys)
    assert res.untouched
    assert "pre-releases are skipped" in res.log


def test_a_dev_build_is_not_put_on_a_prerelease(capsys):
    dev = "registry.example/dev/lib-a:sha-abc1234"
    res = _bump_images([dev], _client(["v1.0.0", "v2.0.0-rc1"]), capsys)
    assert res.files == {"pod.yaml": _manifest(f"{IMAGE}:1.0.0")}


@pytest.mark.parametrize(("pin", "expected"), [("1.0.0", "1.1.0"), ("2.0.0-rc1", "2.0.0-rc2")])
def test_a_tag_template_suffix_does_not_make_the_pin_a_prerelease(capsys, pin, expected):
    client = _client(["v1.0.0", "v1.1.0", "v2.0.0-rc1", "v2.0.0-rc2"])
    res = _bump_images([f"{IMAGE}:{pin}-slim"], client, capsys, tag_template="{version}-slim")
    assert res.files == {"pod.yaml": _manifest(f"{IMAGE}:{expected}-slim")}


SLIM = "{version}-slim"


@pytest.mark.parametrize(
    "template",
    [SLIM, "v{version}-slim", "{version}_slim", "release-{version}", "py312-{version}-slim"],
)
def test_containers_on_the_latest_with_the_template_suffix_are_up_to_date(capsys, template):
    ref = f"{IMAGE}:{template.replace('{version}', '2.0.0')}"
    res = _bump_images([ref, ref], _client(["v2.0.0"]), capsys, tag_template=template)
    assert res.untouched
    assert res.files == {"pod.yaml": _manifest(ref, ref)}
    assert "up to date (running 2.0.0, latest 2.0.0)" in res.log


def test_image_prerelease_pin_moves_past_an_older_stable_release(capsys):
    client = _client(["v1.0.0", "v2.0.0-rc1", "v2.0.0-rc2"], release="v1.0.0")
    res = _bump_images(
        [f"{IMAGE}:release-2.0.0-rc1"], client, capsys, tag_template="release-{version}"
    )
    assert res.rc == 0
    assert res.files == {"pod.yaml": _manifest(f"{IMAGE}:release-2.0.0-rc2")}


def test_only_the_container_behind_is_raised_with_the_template_suffix(capsys):
    current = f"{IMAGE}:2.0.0-slim@sha256:abc"
    images = [current, f"{IMAGE}:1.0.0-slim"]
    res = _bump_images(images, _client(["v2.0.0"]), capsys, tag_template=SLIM)
    assert res.files == {"pod.yaml": _manifest(current, f"{IMAGE}:2.0.0-slim")}
    assert "set 1 container image(s)" in res.log
    assert len(res.commits) == len(res.client.pulls) == 1


@pytest.mark.parametrize(
    ("pin", "tags", "expected"),
    [
        ("2.0.0-rc1", ["v2.0.0-rc1", "v2.0.0-rc2"], "2.0.0-rc2"),
        ("2.0.0-rc1", ["v2.0.0-rc1", "v2.0.0-rc2", "v2.0.0"], "2.0.0"),
        ("2.0.0-rc1", ["v2.0.0-rc1"], None),
        # read with its suffix, "1-slim" is no number and would outrank 2
        ("2.0.0-rc.1", ["v2.0.0-rc.1", "v2.0.0-rc.2"], "2.0.0-rc.2"),
    ],
)
def test_a_prerelease_with_the_template_suffix(capsys, pin, tags, expected):
    pin = f"{IMAGE}:{pin}-slim"
    res = _bump_images([pin], _client(tags), capsys, tag_template=SLIM)
    assert res.rc == 0
    assert res.files == {"pod.yaml": _manifest(f"{IMAGE}:{expected}-slim" if expected else pin)}
    assert len(res.commits) == len(res.client.pulls) == (1 if expected else 0)


def test_a_tag_without_the_template_suffix_counts_as_its_version(capsys):
    # The missing suffix alone is no reason for a PR; the next bump adds it.
    images = [f"{IMAGE}:2.0.0", f"{IMAGE}:2.0.0-slim"]
    res = _bump_images(images, _client(["v2.0.0"]), capsys, tag_template=SLIM)
    assert res.untouched
    res = _bump_images(images, _client(["v2.1.0"]), capsys, tag_template=SLIM)
    assert res.files == {"pod.yaml": _manifest(*[f"{IMAGE}:2.1.0-slim"] * 2)}


def test_image_only_older_containers_are_raised(capsys):
    dev = "registry.example/dev/lib-a:sha-abc1234"
    ahead, same = f"{IMAGE}:v3.0.0", f"{IMAGE}:2.0.0@sha256:abc"
    images = [ahead, same, f"{IMAGE}:1.0.0", dev]
    new = f"{IMAGE}:2.0.0"
    res = _bump_images(images[:3], _client(release="v2.0.0"), capsys)
    assert res.files == {"pod.yaml": _manifest(ahead, same, new)}
    assert "set 1 container image(s)" in res.log
    # a container on no release at all is still put back, next to the ones left alone
    res = _bump_images(images, _client(release="v2.0.0"), capsys)
    assert res.files == {"pod.yaml": _manifest(ahead, same, new, new)}
