"""Command-line entrypoints wiring the real adapters to the flows.

Config comes from three layers, most-specific first:

    CLI flag / env var   ->   deputy.toml   ->   built-in default

Usage (in a workflow, after installing deputy):

    deputy pr-review        # on: pull_request
    deputy tag-on-merge     # on: push to main (or a legacy pull_request_target closed)
    deputy gitops-update --target web-app-beta --tag sha-abc-42   # from deputy.toml
    deputy gitops-update --all --tag sha-abc-42                       # every target
    deputy gitops-update --image ghcr.io/o/a:1.2.3 \\                  # ad-hoc, no toml
        --file deploy.yaml --kind Deployment \\
        --image-path spec.template.spec.containers.0.image
    deputy release-watch --all                    # open/update dep-bump PRs (from deputy.toml)
    deputy release-watch --target some-lib --dry-run   # compute + print, open nothing
    deputy release-watch --group stack --dry-run --json   # one PR for several upstreams
    deputy release-watch --group stack --pin lib=1.2.3 --only --no-commit --json > plan.json
    deputy release-watch --publish plan.json            # commit/push/PR what plan.json says

Env used:
    GITHUB_TOKEN        REST auth for comments/labels (pr-review)
    GH_TOKEN            REST auth for tag-on-merge (the pushed commit's PR, Releases)
    GH_TOKEN            REST auth for release-watch (bump PRs; also the upstream
                        lookup unless DEPUTY_UPSTREAM_API_URL is set)
    DEPUTY_API_URL      REST base of the forge hosting GITHUB_REPOSITORY
                        (default: GITHUB_API_URL, else https://api.github.com)
    DEPUTY_UPSTREAM_API_URL  REST base to look upstream releases up on, when that
                        is another forge than the PRs (e.g. GitHub from Forgejo)
    DEPUTY_UPSTREAM_TOKEN    token for DEPUTY_UPSTREAM_API_URL (default: anonymous)
    GITHUB_API_URL      REST base (provided by Actions; Forgejo points it at /api/v1)
    GITHUB_REPOSITORY   "owner/repo" (provided by Actions)
    GITHUB_EVENT_PATH   event payload JSON (provided by Actions)
    GITHUB_EVENT_NAME, GITHUB_ACTOR  tell a run GitHub withholds secrets from
                        (Dependabot, fork PR) from a repo without SOURCE_KEY
    GITHUB_RUN_ATTEMPT  above 1 on a re-run: tag-on-merge then finishes a release that
                        is already tagged instead of bumping again
    GITHUB_RUN_ID       named in tag-on-merge's release commits (Deputy-Run-Id), so that
                        a re-run knows its own release
    HAS_SOURCE_KEY      "true"/"false" — informational SOURCE_KEY presence (pr-review)
    DEPUTY_TOML         path to deputy.toml (default: ./deputy.toml)
    DEPUTY_MARKER       override the sticky-comment marker
    DEPUTY_DEFAULT_LABEL  override [pr_review].default_label (release-auto by default)
    DEPUTY_CONFIG       use an existing semantic-release config file as-is
                        (back-compat; otherwise deputy renders one from [release])
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from dataclasses import replace

from .actions_io import (
    is_push_event,
    is_rerun,
    read_event,
    secrets_withheld_from,
    workflow_run_id,
)
from .availability import HttpAvailability
from .comment import MARKER
from .config import (
    ConfigError,
    compose_image,
    fill_template,
    find_release_watch_group,
    find_release_watch_target,
    find_target,
    gitops_targets,
    grouped_target_names,
    load_config,
    release_watch_groups,
    release_watch_targets,
    resolve_default_label,
    resolve_image_ref,
    version_json_paths,
    with_run_id,
    write_release_config,
)
from .flows import create_sshkey, gitops_update, pr_review, release_watch, tag_on_merge
from .github import GitHubError, RestGitHubClient
from .gitutils import CheckoutNotRestoredError
from .packages import release_packages
from .release_watch import parse_pin_args
from .release_watch_plan import (
    IO_ERRORS,
    MODE_DRY_RUN,
    MODE_NO_COMMIT,
    MODE_PUSH,
    ReleaseWatchEngine,
    publish_report,
    render_summary,
    run_units,
    unit_for_group,
    unit_for_target,
)
from .sshkey import DEFAULT_KEY_DIR, STATE_PATH, load_stored_email, save_stored_email


def _release_config_path(cfg: dict, run_id: str | None = None) -> str:
    """Path to the semantic-release config for the version calc / tagger.

    ``DEPUTY_CONFIG`` (back-compat) points at an existing config file used as-is;
    otherwise deputy renders one from its defaults plus deputy.toml's [release],
    with ``run_id`` in the release commit's message.
    """
    explicit = os.environ.get("DEPUTY_CONFIG")
    return explicit if explicit else write_release_config(with_run_id(cfg.get("release"), run_id))


def _marker(cfg: dict) -> str:
    return os.environ.get("DEPUTY_MARKER") or cfg.get("pr_review", {}).get("marker") or MARKER


def cmd_pr_review(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    client = _consumer_client(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    event = read_event()
    try:
        return pr_review(
            event,
            client,
            has_source_key=os.environ.get("HAS_SOURCE_KEY") == "true",
            secrets_withheld_from=secrets_withheld_from(event),
            marker=_marker(cfg),
            config_file=_release_config_path(cfg),
            default_label=resolve_default_label(cfg),
            packages=release_packages(cfg),
        )
    except GitHubError as exc:
        hint = " (the API does not accept GITHUB_TOKEN)" if exc.status == 401 else ""
        print(f"deputy: error: {exc}{hint}", file=sys.stderr)
        return 1


def cmd_tag_on_merge(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    run_id = workflow_run_id()
    packages = [
        replace(package, overrides=with_run_id(package.overrides, run_id))
        for package in release_packages(cfg)
    ]
    event = read_event()
    client = None
    # The client finds a pushed commit's PR (push trigger) and creates the
    # per-package GitHub Releases ([[release.packages]]). A legacy
    # pull_request_target run without packages needs neither.
    if packages or is_push_event(event):
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
        client = _consumer_client(token, os.environ["GITHUB_REPOSITORY"])
    return tag_on_merge(
        event,
        config_file=_release_config_path(cfg, run_id),
        default_label=resolve_default_label(cfg),
        version_json=version_json_paths(cfg),
        packages=packages,
        client=client,
        rerun=is_rerun(),
        run_id=run_id,
    )


def cmd_gitops_update(args: argparse.Namespace) -> int:
    if args.all and args.target:
        _fail("use either --target or --all, not both")

    cfg = load_config(args.config)

    if args.all or args.target:
        if args.all:
            targets = gitops_targets(cfg)
            if not targets:
                _fail("--all given but deputy.toml declares no [[gitops]] targets")
        else:
            targets = [find_target(cfg, name) for name in args.target]
        if not (args.tag or args.image):
            _fail("--target/--all needs --tag (or an explicit --image)")
        return _bump_each(args, cfg, targets)

    # Ad-hoc mode: everything on the command line, no deputy.toml needed.
    missing = [
        name
        for name, val in (
            ("--image", args.image),
            ("--file", args.file),
            ("--kind", args.kind),
            ("--image-path", args.image_path),
        )
        if not val
    ]
    if missing:
        _fail(f"without --target/--all these are required: {', '.join(missing)}")
    return _bump_each(args, cfg, [None])


def _bump_each(args: argparse.Namespace, cfg: dict, targets: list[dict | None]) -> int:
    """Bump every target; one that fails is reported by name and the others still run."""
    names = [
        str(t.get("name") or f"target {i}") if t is not None else args.file
        for i, t in enumerate(targets, start=1)
    ]
    rc = 0
    for i, (name, target) in enumerate(zip(names, targets, strict=True)):
        try:
            rc |= _bump_one(args, cfg, target)
        except CheckoutNotRestoredError as exc:
            # Another target's commit or push from this checkout could take it along.
            print(f"[{name}] error: {exc}", file=sys.stderr)
            for skipped in names[i + 1 :]:
                print(f"[{skipped}] not run: {name} is still in the checkout", file=sys.stderr)
            return 1
        except (ValueError, *IO_ERRORS) as exc:
            print(f"[{name}] error: {str(exc) or type(exc).__name__}", file=sys.stderr)
            rc = 1
    return rc


# Target keys only the plan/apply engine understands. A target using any of them
# is bumped through it even on a plain run; one using none keeps the original
# one-target-one-PR flow, byte for byte.
_ENGINE_TARGET_KEYS = ("follows", "available", "run", "run_env", "locations", "source", "aliases")
# Keys the original flow handles for an image target, which the engine cannot bump;
# on a pattern target they need the engine too.
_PR_TARGET_KEYS = ("label_on_update", "pr_body", "release_url")


def _uses_engine(target: dict) -> bool:
    keys = _ENGINE_TARGET_KEYS
    if target.get("image") is None:
        keys += _PR_TARGET_KEYS
    return any(target.get(k) is not None for k in keys)


def cmd_release_watch(args: argparse.Namespace) -> int:
    if args.all and (args.target or args.group):
        _fail("use either --all or --target/--group, not both")
    if args.dry_run and args.no_commit:
        _fail("use either --dry-run or --no-commit, not both")
    if args.only and not args.pin:
        _fail("--only needs at least one --pin")
    if args.publish and (
        args.all
        or args.target
        or args.group
        or args.pin
        or args.dry_run
        or args.no_commit
        or args.branch
        or args.title
    ):
        _fail(
            "--publish takes the report alone, without a target selection, --pin, "
            "--dry-run, --no-commit, --branch or --title"
        )

    cfg = load_config(args.config)
    log = (lambda msg: print(msg, file=sys.stderr)) if args.json else print

    consumer_repo = os.environ.get("GITHUB_REPOSITORY", "")
    client = _consumer_client(os.environ.get("GH_TOKEN", ""), consumer_repo)

    if args.publish:
        report = json.loads(pathlib.Path(args.publish).read_text(encoding="utf-8"))
        try:
            rc, out = publish_report(report, client, repo_dir=args.repo_dir or ".", log=log)
        except ValueError as exc:
            _fail(str(exc))
        return _emit(args, out, rc)

    targets = release_watch_targets(cfg)
    by_name = {t["name"]: t for t in targets}
    grouped = grouped_target_names(cfg)
    # An unknown --target/--group name raises KeyError, as it always has.
    if args.all:
        groups = release_watch_groups(cfg)
        if not targets:
            _fail("--all given but deputy.toml declares no [[release_watch]] targets")
        singles = [t for t in targets if t["name"] not in grouped]
    elif args.target or args.group:
        groups = [find_release_watch_group(cfg, name) for name in args.group]
        singles = [find_release_watch_target(cfg, name) for name in args.target]
    else:
        _fail("release-watch needs --all, --target, --group or --publish")
    for g in groups:
        for name in g.get("targets", []):
            if name not in by_name:
                _fail(f"group {g.get('name')!r} names unknown target {name!r}")
    try:
        pins = parse_pin_args(args.pin)
    except ValueError as exc:
        _fail(str(exc))

    engine_flags = (
        args.json or args.pin or args.no_commit or args.summary or args.branch or args.title
    )
    if engine_flags:
        legacy, engine_singles = [], singles
    else:
        legacy = [t for t in singles if not _uses_engine(t)]
        engine_singles = [t for t in singles if _uses_engine(t)]

    if (args.branch or args.title) and len(groups) + len(engine_singles) != 1:
        _fail("--branch/--title apply to a single group or target run")

    # Upstream releases may live on another forge than the consumer repo (PRs on
    # Forgejo, releases on GitHub). Only then is a second client needed; otherwise
    # the one client serves both, as before.
    upstream_client = None
    upstream_api = os.environ.get("DEPUTY_UPSTREAM_API_URL")
    if upstream_api:
        upstream_token = os.environ.get("DEPUTY_UPSTREAM_TOKEN", "")
        upstream_client = RestGitHubClient(upstream_token, consumer_repo, api=upstream_api)

    rc = 0
    if legacy:
        rc |= release_watch(
            legacy,
            client,
            repo_dir=args.repo_dir or ".",
            base=args.base,
            dry_run=args.dry_run,
            upstream_client=upstream_client,
        )
    if not (groups or engine_singles):
        return rc

    try:
        units = [unit_for_group(g, branch=args.branch, title=args.title) for g in groups]
        units += [unit_for_target(t, branch=args.branch, title=args.title) for t in engine_singles]
        engine = ReleaseWatchEngine(
            by_name,
            client,
            upstream_client=upstream_client,
            availability=HttpAvailability(),
            repo_dir=args.repo_dir or ".",
            base=args.base,
            mode=MODE_DRY_RUN if args.dry_run else MODE_NO_COMMIT if args.no_commit else MODE_PUSH,
            pins=pins,
            only=args.only,
            log=log,
        )
    except (KeyError, ValueError) as exc:
        _fail(exc.args[0] if exc.args else str(exc))
    selected = {n for u in units for n in u.targets}
    for name in engine.pins:
        if name not in selected:
            _fail(f"--pin {name!r}: that target is not part of this run")

    unit_rc, report = run_units(units, engine)
    return _emit(args, report, rc | unit_rc)


def _emit(args: argparse.Namespace, report: dict, rc: int) -> int:
    """Print the JSON report (stdout) and/or append the Markdown summary."""
    if args.json:
        print(json.dumps(report, indent=2))
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(render_summary(report))
    return rc


def _consumer_api() -> str:
    """REST base URL of the forge hosting the consumer repo.

    ``DEPUTY_API_URL`` wins; else ``GITHUB_API_URL``, which GitHub Actions sets to
    its API and Forgejo Actions sets to the instance's ``/api/v1``; else public
    GitHub.
    """
    return (
        os.environ.get("DEPUTY_API_URL")
        or os.environ.get("GITHUB_API_URL")
        or "https://api.github.com"
    )


def _consumer_client(token: str, repo: str) -> RestGitHubClient:
    """The client for the consumer repo, the same for every command but its token."""
    return RestGitHubClient(token, repo, _consumer_api())


def _check_target(args: argparse.Namespace, target: dict) -> None:
    """Raise :class:`ConfigError` for a value of a [[gitops]] table that cannot be used."""
    for key in ("image", "file", "image_path"):
        if not (getattr(args, key) or target.get(key)):
            raise ConfigError(f"{key!r} is missing or empty in its [[gitops]] table")
    for key in ("name", "image", "repo_dir", "file", "kind", "image_path", "message"):
        if not isinstance(target.get(key, ""), str):
            raise ConfigError(f"{key!r} must be a string, not {target[key]!r}")


def _bump_one(args: argparse.Namespace, cfg: dict, target: dict | None) -> int:
    """Resolve one target's fields (CLI flag > deputy.toml > default) and bump it."""
    t = target or {}
    _check_target(args, t)
    base_ref = args.image or resolve_image_ref(cfg, t["image"])
    if not isinstance(base_ref, str):
        raise ConfigError(f"[images] {t['image']!r} must be a string, not {base_ref!r}")
    image = compose_image(base_ref, args.tag)
    name = t.get("name", "")
    template = args.message or t.get("message") or "chore(gitops): set {kind} image to {image}"
    kind = args.kind or t.get("kind")
    message = fill_template(template, name=name, tag=args.tag or "", image=image, kind=kind or "")
    return gitops_update(
        repo_dir=args.repo_dir or t.get("repo_dir", "."),
        file=args.file or t["file"],
        kind=kind,
        image_path=args.image_path or t["image_path"],
        image=image,
        push=not args.no_push,
        message=message,
    )


def _fail(msg: str) -> int:
    print(f"deputy: error: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _add_config_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default=None, help="path to deputy.toml (default: ./deputy.toml)")


def cmd_sshkey(args: argparse.Namespace) -> int:
    key_dir = pathlib.Path(os.path.expanduser(args.out or DEFAULT_KEY_DIR))
    state_path = pathlib.Path(os.path.expanduser(STATE_PATH))
    result = create_sshkey(
        cli_email=args.email,
        key_dir=key_dir,
        state_path=state_path,
        print_private=args.print,
        load_email=load_stored_email,
        save_email=save_stored_email,
        exists=lambda p: p.exists(),
        make_dir=lambda d: d.mkdir(parents=True, exist_ok=True),
        runner=lambda cmd: subprocess.run(cmd, check=True),
        read_text=lambda p: p.read_text(encoding="utf-8"),
    )
    print(f"Created ed25519 key for {result['email']} ({result['email_source']} email)")
    print(f"  private: {result['private_key_path']}")
    print(f"  public : {result['public_key_path']}")
    print("\nPublic key — add as a repo Deploy key (Settings -> Deploy keys):")
    print(result["public_key"])
    if args.print:
        print("\nPrivate key — paste into the CI secret; keep it secret:")
        print(result["private_key"], end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deputy")
    sub = parser.add_subparsers(dest="command", required=True)

    pr = sub.add_parser("pr-review", help="check a PR and post the sticky review comment")
    _add_config_arg(pr)

    tg = sub.add_parser("tag-on-merge", help="tag/release a merged PR per its release label")
    _add_config_arg(tg)

    g = sub.add_parser(
        "gitops-update", help="bump a container image in a gitops YAML file and push"
    )
    _add_config_arg(g)
    g.add_argument(
        "--target", action="append", default=[], help="deputy.toml [[gitops]] name (repeatable)"
    )
    g.add_argument("--all", action="store_true", help="bump every deputy.toml [[gitops]] target")
    g.add_argument("--tag", default=None, help="tag to apply to the target's image ref")
    g.add_argument(
        "--image", default=None, help="full image ref (ad-hoc) or ref override for a target"
    )
    g.add_argument("--repo-dir", default=None, help="path to the checked-out gitops repo")
    g.add_argument("--file", default=None, help="YAML file to patch, relative to --repo-dir")
    g.add_argument("--kind", default=None, help="k8s kind to match (e.g. Deployment)")
    g.add_argument("--image-path", default=None, help="dotted path to the image field")
    g.add_argument(
        "--message", default=None, help="commit message; {name}/{tag}/{image}/{kind} templated"
    )
    g.add_argument("--no-push", action="store_true", help="commit but do not push")

    rw = sub.add_parser(
        "release-watch",
        help="open/update PRs bumping pinned deps to watched upstreams' latest releases",
    )
    _add_config_arg(rw)
    rw.add_argument(
        "--target",
        action="append",
        default=[],
        help="deputy.toml [[release_watch]] name (repeatable)",
    )
    rw.add_argument("--all", action="store_true", help="check every [[release_watch]] target")
    rw.add_argument(
        "--dry-run",
        action="store_true",
        help="compute and print bumps without writing, committing, or opening PRs",
    )
    rw.add_argument("--base", default="main", help="base branch for the bump PRs (default: main)")
    rw.add_argument("--repo-dir", default=None, help="path to the checked-out consumer repo")
    rw.add_argument(
        "--group",
        action="append",
        default=[],
        help="deputy.toml [[release_watch_group]] name (repeatable): its targets in one PR",
    )
    rw.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="NAME=VERSION",
        help="force a target (or alias) to an exact version; still validated (repeatable)",
    )
    rw.add_argument(
        "--only",
        action="store_true",
        help="with --pin: targets not named stay where they are (followers still follow)",
    )
    rw.add_argument(
        "--no-commit",
        action="store_true",
        help="rewrite the pins and run the run commands, but commit, push and open nothing",
    )
    rw.add_argument(
        "--json",
        action="store_true",
        help="print the machine-readable report on stdout (logs go to stderr)",
    )
    rw.add_argument(
        "--summary",
        default=None,
        metavar="PATH",
        help="append a Markdown report to PATH (e.g. $GITHUB_STEP_SUMMARY)",
    )
    rw.add_argument(
        "--publish",
        default=None,
        metavar="REPORT",
        help="commit, push and open the PRs a --no-commit --json run reported",
    )
    rw.add_argument("--branch", default=None, help="override the head branch (one group/target)")
    rw.add_argument(
        "--title", default=None, help="override the PR title template (one group/target)"
    )

    sk = sub.add_parser(
        "sshkey",
        help="generate an ed25519 SSH key (e.g. a CI deploy key), remembering the email",
    )
    sk.add_argument(
        "--email",
        default=None,
        help="comment email for the key; if omitted, the last-used email is reused",
    )
    sk.add_argument(
        "--out", default=None, help=f"directory to write the key into (default: {DEFAULT_KEY_DIR})"
    )
    sk.add_argument(
        "--print",
        action="store_true",
        help="also print the PRIVATE key (for pasting into a CI secret)",
    )

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except ConfigError as exc:
        return _fail(str(exc))


def _run(args: argparse.Namespace) -> int:
    if args.command == "pr-review":
        return cmd_pr_review(args)
    if args.command == "tag-on-merge":
        return cmd_tag_on_merge(args)
    if args.command == "gitops-update":
        return cmd_gitops_update(args)
    if args.command == "release-watch":
        return cmd_release_watch(args)
    if args.command == "sshkey":
        return cmd_sshkey(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
