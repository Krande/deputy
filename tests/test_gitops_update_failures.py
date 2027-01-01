"""gitops-update: a failing target is contained, in a real checkout with a real origin."""

from __future__ import annotations

import subprocess

import pytest

from deputy import cli, flows, gitutils
from release_repo import clone, commit, git, make_release_repo

NAMES = ("one", "two", "three")
IMAGE_PATH = "spec.containers.0.image"


def _manifest(name, tag="1.0.0"):
    return (
        f"kind: Pod\nmetadata:\n  name: {name}  # kept\nspec:\n  containers:\n"
        f"    - name: main\n      image: registry.example.com/{name}:{tag}\n"
    )


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.delenv("DEPUTY_TOML", raising=False)
    files = {f"{name}.yaml": _manifest(name) for name in NAMES} | {"notes.txt": "notes\n"}
    return make_release_repo(tmp_path, monkeypatch, files=files, tags=())


def _config(work, names=NAMES, **over):
    """A deputy.toml beside the checkout; ``over`` maps a target to raw TOML values."""
    blocks = []
    for name in names:
        values = {
            "name": f'"{name}"',
            "image": f'"registry.example.com/{name}"',
            "file": f'"{name}.yaml"',
            "kind": '"Pod"',
            "image_path": f'"{IMAGE_PATH}"',
            "message": '"chore({name}): deploy {tag}"',
        } | over.get(name, {})
        lines = [f"{key} = {value}" for key, value in values.items() if value is not None]
        blocks.append("\n".join(["[[gitops]]", *lines]))
    path = work.parent / "deputy.toml"
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    return str(path)


def _run(config, *args):
    return cli.main(["gitops-update", "--config", config, *(args or ("--all",)), "--tag", "2.0.0"])


def _origin(work, *args):
    return git(work.parent / "origin.git", *args)


def _pushed(work):
    """The pushed commits after the first one, oldest first: (subject, files)."""
    out = []
    for sha in _origin(work, "rev-list", "--reverse", "main").splitlines()[1:]:
        subject, *files = _origin(work, "show", "--format=%s", "--name-only", sha).split()
        out.append((subject, files[2:]))
    return out


def _deployed(*names):
    return [(f"chore({name}):", [f"{name}.yaml"]) for name in names]


def _hook(repo, name, script):
    path = repo / "hooks" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)


def _refuse_commit_of(work, name):
    _hook(
        work / ".git", "pre-commit", f"! git diff --cached --name-only | grep -qx '{name}[.]yaml'"
    )


def _refuse_push_of(work, name):
    _hook(
        work.parent / "origin.git",
        "pre-receive",
        f"while read old new ref; do git log --format=%s $old..$new | grep -q '({name})' && exit 1\n"
        "done\nexit 0",
    )


def _breakage(work, kind):
    """Break target "two" in the way ``kind`` says; the config and a part of the reason."""
    two = work / "two.yaml"
    if kind == "missing file":
        return _config(work, two={"file": '"gone.yaml"'}), "gone.yaml"
    if kind == "directory":
        return _config(work, two={"file": '".git"'}), ".git"
    if kind == "no matching kind":
        return _config(work, two={"kind": '"Deployment"'}), "two.yaml: no YAML document with kind="
    if kind == "no matching path":
        return _config(work, two={"image_path": '"spec.initContainers.0.image"'}), (
            "two.yaml: image path 'spec.initContainers.0.image' does not exist"
        )
    if kind == "missing last key":
        return _config(work, two={"image_path": '"spec.containers.0.imgae"'}), (
            "two.yaml: image path 'spec.containers.0.imgae' does not exist"
        )
    if kind == "path through a scalar":
        return _config(work, two={"image_path": '"kind.name.image"'}), "'kind.name.image'"
    if kind == "index out of range":
        return _config(work, two={"image_path": '"spec.containers.4.image"'}), "containers.4"
    if kind == "invalid yaml":
        commit(work, "chore: break", {"two.yaml": "kind: Pod\nspec: [\n"})
        return _config(work), "two.yaml: "
    if kind == "list document":
        commit(work, "chore: break", {"two.yaml": "- kind: Pod\n"})
        return _config(work), "two.yaml: no YAML document with kind="
    if kind == "not utf-8":
        two.write_bytes(b"kind: \xff\n")
        git(work, "commit", "-qam", "chore: break")
        git(work, "push", "-q")
        return _config(work), "two.yaml: "
    if kind == "refused commit":
        _refuse_commit_of(work, "two")
        return _config(work), "'commit'"
    if kind == "refused push":
        _refuse_push_of(work, "two")
        return _config(work), "'push'"
    raise AssertionError(kind)


KINDS = (
    "missing file",
    "directory",
    "no matching kind",
    "no matching path",
    "missing last key",
    "path through a scalar",
    "index out of range",
    "invalid yaml",
    "list document",
    "not utf-8",
    "refused commit",
    "refused push",
)


@pytest.mark.parametrize("kind", KINDS)
def test_the_targets_around_a_failing_one_are_pushed(work, capfd, kind):
    config, reason = _breakage(work, kind)
    before = _pushed(work)

    assert _run(config) == 1

    err = capfd.readouterr().err
    assert "[two] error: " in err
    assert reason in err.split("[two] error: ")[1]
    assert "Traceback" not in err
    assert "[one]" not in err and "[three]" not in err
    assert _pushed(work) == before + _deployed("one", "three")
    # Nothing of the failed target is left: not in the branch, the index or the files.
    assert git(work, "rev-parse", "HEAD") == _origin(work, "rev-parse", "main")
    assert git(work, "status", "--porcelain") == ""


@pytest.mark.parametrize("kind", KINDS)
def test_a_single_failing_target(work, capfd, kind):
    config, reason = _breakage(work, kind)
    before = git(work, "rev-parse", "HEAD")

    assert _run(config, "--target", "two") == 1

    err = capfd.readouterr().err
    assert reason in err.split("[two] error: ")[1]
    assert "Traceback" not in err
    assert git(work, "rev-parse", "HEAD") == before == _origin(work, "rev-parse", "main")
    assert git(work, "status", "--porcelain") == ""


def test_all_good_targets_are_pushed_in_order(work, capfd):
    assert _run(_config(work)) == 0
    assert _pushed(work) == _deployed(*NAMES)
    assert "error" not in capfd.readouterr().err
    assert git(work, "show", "HEAD:two.yaml") == _manifest("two", "2.0.0").strip()


def test_several_named_targets_go_on_too(work, capfd):
    config = _config(work, one={"file": '"gone.yaml"'})
    assert _run(config, "--target", "one", "--target", "three") == 1
    assert _pushed(work) == _deployed("three")
    assert "[one] error: " in capfd.readouterr().err


def test_every_failing_target_is_named(work, capfd):
    config = _config(work, one={"file": '"gone.yaml"'}, three={"kind": '"Job"'})
    assert _run(config) == 1
    err = capfd.readouterr().err
    assert "[one] error: " in err and "[three] error: " in err
    assert _pushed(work) == _deployed("two")


def test_ad_hoc_failure_names_the_file(work, capfd):
    args = ["--image", "registry.example.com/x:2", "--kind", "Pod", "--image-path", IMAGE_PATH]
    assert cli.main(["gitops-update", *args, "--file", "gone.yaml"]) == 1
    err = capfd.readouterr().err
    assert "[gone.yaml] error: " in err
    assert "Traceback" not in err


# ── a push that fails ─────────────────────────────────────────────────────────


def test_a_target_whose_push_failed_is_pushed_by_the_next_run(work):
    config = _config(work)
    _refuse_push_of(work, "two")
    assert _run(config, "--target", "two") == 1
    (work.parent / "origin.git" / "hooks" / "pre-receive").unlink()

    assert _run(config, "--target", "two") == 0
    assert _pushed(work) == _deployed("two")


def test_an_origin_that_is_ahead_refuses_every_target(work, tmp_path, monkeypatch, capfd):
    before = git(work, "rev-parse", "HEAD")
    commit(clone(tmp_path, "other", monkeypatch), "chore: elsewhere")
    monkeypatch.chdir(work)

    assert _run(_config(work)) == 1

    err = capfd.readouterr().err
    assert all(f"[{name}] error: " in err for name in NAMES)
    assert git(work, "rev-parse", "HEAD") == before
    assert git(work, "status", "--porcelain") == ""


def test_an_earlier_local_commit_survives_a_failed_push(work):
    (work / "notes.txt").write_text("local\n")
    git(work, "commit", "-qam", "chore: local")
    local = git(work, "rev-parse", "HEAD")
    _refuse_push_of(work, "two")

    assert _run(_config(work), "--target", "two") == 1

    assert git(work, "rev-parse", "HEAD") == local


def test_without_push_only_the_failed_target_is_missing(work):
    _refuse_commit_of(work, "two")
    assert _run(_config(work), "--all", "--no-push") == 1
    assert _pushed(work) == []
    subjects = git(work, "log", "--format=%s", "origin/main..HEAD").splitlines()
    assert subjects == ["chore(three): deploy 2.0.0", "chore(one): deploy 2.0.0"]


def test_a_failed_push_of_the_first_commit_of_a_repository(tmp_path, work):
    fresh = tmp_path / "fresh"
    git(tmp_path, "init", "-q", "-b", "main", "fresh")  # no origin to push to
    (fresh / "two.yaml").write_text(_manifest("two"))
    config = _config(work, two={"repo_dir": f'"{fresh}"'})

    assert _run(config, "--target", "two") == 1

    assert git(fresh, "status", "--porcelain") == "?? two.yaml"
    assert git(fresh, "for-each-ref") == ""
    assert (fresh / "two.yaml").read_text() == _manifest("two")


# ── uncommitted work in the checkout ──────────────────────────────────────────


@pytest.mark.parametrize("refuse", [_refuse_commit_of, _refuse_push_of])
def test_uncommitted_work_is_as_it_was_after_a_failure(work, refuse):
    # Staged and further edited, both in the target's own file and in another one.
    for name in ("two.yaml", "notes.txt"):
        path = work / name
        path.write_text(path.read_text() + "# staged\n")
        git(work, "add", name)
        path.write_text(path.read_text() + "# not staged\n")
    (work / "new.txt").write_text("new\n")

    def state():
        return [
            git(work, *args)
            for args in (
                ("status", "--porcelain"),
                ("diff", "--cached"),
                ("diff",),
                ("rev-parse", "HEAD"),
            )
        ]

    before = state()
    refuse(work, "two")

    assert _run(_config(work), "--target", "two") == 1

    assert state() == before


def test_an_untracked_manifest_stays_untracked(work):
    (work / "extra.yaml").write_text(_manifest("extra"))
    _refuse_push_of(work, "two")

    assert _run(_config(work, two={"file": '"extra.yaml"'})) == 1

    assert git(work, "status", "--porcelain") == "?? extra.yaml"
    assert (work / "extra.yaml").read_text() == _manifest("extra")
    assert _pushed(work) == _deployed("one", "three")


def test_a_linked_worktree_is_put_back_too(work, tmp_path):
    linked = tmp_path / "linked"
    git(work, "worktree", "add", "-q", "-b", "side", str(linked), "main")
    (linked / "notes.txt").write_text("staged\n")
    git(linked, "add", "notes.txt")
    _refuse_commit_of(work, "two")

    assert _run(_config(work, two={"repo_dir": f'"{linked}"'}), "--target", "two") == 1

    assert git(linked, "status", "--porcelain") == "M  notes.txt"


def test_what_a_failing_hook_staged_is_not_in_the_next_commit(work):
    _hook(
        work / ".git",
        "pre-commit",
        "git diff --cached --name-only | grep -qx 'two[.]yaml' || exit 0\n"
        "echo changed > notes.txt; git add notes.txt; exit 1",
    )
    assert _run(_config(work)) == 1
    assert _pushed(work) == _deployed("one", "three")


def test_a_locked_index_fails_the_target_and_puts_the_file_back(work, capfd):
    lock = work / ".git" / "index.lock"
    lock.touch()
    assert _run(_config(work), "--target", "two") == 1
    assert "[two] error: " in capfd.readouterr().err
    assert (work / "two.yaml").read_text() == _manifest("two")
    assert lock.exists()


def test_a_write_that_fails_halfway_is_taken_back(work, monkeypatch):
    def writer(path, text):
        (work / path).write_text(text[:10])
        raise OSError("no space left")

    with pytest.raises(OSError, match="no space left"):
        flows.gitops_update(
            repo_dir=".",
            file="two.yaml",
            kind="Pod",
            image_path=IMAGE_PATH,
            image="registry.example.com/two:2",
            writer=writer,
        )
    assert git(work, "status", "--porcelain") == ""


def test_the_run_stops_when_a_failed_target_cannot_be_taken_back(work, monkeypatch, capfd):
    _refuse_push_of(work, "two")

    def undo(self):
        raise OSError("read-only file system")

    monkeypatch.setattr(gitutils.CheckoutState, "restore", undo)

    assert _run(_config(work)) == 1

    err = capfd.readouterr().err
    reason = err.split("[two] error: ")[1]
    assert "'push'" in reason and "read-only file system" in reason
    assert "[three] not run" in err
    assert _pushed(work) == _deployed("one")


# ── mistakes in the configuration, and in deputy ──────────────────────────────


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("image", None),
        ("file", None),
        ("image_path", None),
        ("image", '""'),
        ("image", "3"),
        ("file", "3"),
        ("kind", "3"),
        ("message", "3"),
        ("repo_dir", "3"),
        ("image_path", '["spec"]'),
    ],
)
def test_a_bad_value_in_one_target_is_that_targets_failure(work, capfd, key, value):
    assert _run(_config(work, two={key: value})) == 1
    assert f"[two] error: '{key}'" in capfd.readouterr().err
    assert _pushed(work) == _deployed("one", "three")


def test_a_bad_value_in_images_is_that_targets_failure(work, capfd):
    config = _config(work, two={"image": '"app"'})
    with open(config, "a", encoding="utf-8") as fh:
        fh.write("\n[images]\napp = 3\n")
    assert _run(config) == 1
    assert "[two] error: [images] 'app'" in capfd.readouterr().err
    assert _pushed(work) == _deployed("one", "three")


def test_a_target_without_a_name_is_reported_by_its_position(work, capfd):
    assert _run(_config(work, two={"name": None, "file": '"gone.yaml"'})) == 1
    assert "[target 2] error: " in capfd.readouterr().err


def test_a_target_without_a_kind_still_matches_a_document_without_one(work):
    commit(work, "chore: values", {"two.yaml": "image: registry.example.com/two:1\n"})
    config = _config(work, two={"kind": None, "image_path": '"image"'})
    assert _run(config, "--target", "two") == 0
    assert git(work, "show", "HEAD:two.yaml") == "image: registry.example.com/two:2.0.0"


def test_an_unknown_target_name_changes_nothing(work):
    with pytest.raises(KeyError, match="nope"):
        _run(_config(work), "--target", "one", "--target", "nope")
    assert _pushed(work) == []


@pytest.mark.parametrize("error", [TypeError, KeyError, AttributeError])
def test_a_programming_error_is_not_contained(work, monkeypatch, error):
    def broken(**kwargs):
        raise error("bug")

    monkeypatch.setattr(cli, "gitops_update", broken)
    with pytest.raises(error, match="bug"):
        _run(_config(work))


def test_the_library_call_raises_and_takes_the_commit_back(work):
    _refuse_push_of(work, "two")
    before = git(work, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        flows.gitops_update(
            repo_dir=".",
            file="two.yaml",
            kind="Pod",
            image_path=IMAGE_PATH,
            image="registry.example.com/two:2",
            message="chore(two): x",
        )
    assert git(work, "rev-parse", "HEAD") == before
