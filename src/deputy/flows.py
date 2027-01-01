"""End-to-end flows, with every side effect injected so they run under pytest.

``pr_review`` and ``tag_on_merge`` take the GitHub client, output writer, version
calculators, and git seeder as parameters (defaulting to the real adapters). The
CLI wires the real ones; tests wire fakes.
"""

from __future__ import annotations

import functools
import os
import pathlib
import subprocess
from collections.abc import Callable, Sequence

from ruamel.yaml.error import YAMLError

from .actions_io import (
    PullRequestEvent,
    annotate,
    is_fork_pull_request,
    is_push_event,
    parse_pull_request,
    parse_push,
)
from .actions_io import append_step_summary as _append_step_summary
from .actions_io import set_output as _set_output
from .comment import MARKER, render_body
from .config import RELEASE_DEFAULTS, fill_template
from .github import GitHubClient, GitHubError, upsert_sticky_comment
from .gitops import container_images, set_container_images, set_image
from .gitutils import (
    CheckoutNotRestoredError,
    CheckoutState,
    commit_and_push,
    commit_to_branch,
    seed_title_commit,
)
from .labels import (
    DEFAULT_LABEL,
    LABEL_PALETTE,
    RELEASE_FORCE_FLAG,
    SILENCE_LABEL,
    BumpDecision,
    decide_bump,
    near_miss,
)
from .no_release import release_settings, release_tag_format, why_no_release
from .packages import (
    Package,
    changed_files,
    package_flag,
    release_notes,
    touched_packages,
)
from .pr_checks import PrChecks, title_ok
from .release_watch import (
    DEFAULT_BRANCH_PREFIX,
    DEFAULT_LABELS,
    DEFAULT_ON_OTHER_IMAGE,
    DEFAULT_PR_TITLE,
    DEFAULT_TAG_TEMPLATE,
    MARKER_TEMPLATE,
    find_all_pinned,
    image_target_containers,
    is_newer,
    is_prerelease,
    none_found,
    normalize_version,
    oldest_version,
    parse_version,
    pick_latest_tag,
    release_pin,
    render_image_pr_body,
    render_pr_body,
    replace_pinned,
    target_files,
)
from .release_watch_plan import (
    StagedEdits,
    edits_line,
    git_restore,
    name_edits,
    put_back,
    uncommitted_copies,
)
from .sshkey import key_basename, keygen_argv, resolve_email, unique_path
from .tags import (
    level_given,
    list_tags,
    release_run_id,
    release_tags_containing,
    tag_version,
)
from .version import (
    UNKNOWN_VERSION_LINE,
    package_version_lines,
    run_package_release,
    run_release,
    version_line_for,
)

#: The HTTP status that means "this token may not write here". It is what a
#: read-only GITHUB_TOKEN gets ("Resource not accessible by integration"): a fork
#: PR under `pull_request`, or a Dependabot PR. A 401 is not that: the API does not
#: accept the token at all.
_READ_ONLY_STATUS = 403


class _PrWriter:
    """Runs pr-review's PR writes, switching to read-only on the first refusal.

    Under ``pull_request`` a fork PR's token cannot comment or label. That is not
    a failure of the review: the checks still decide pass/fail, and the comment
    goes to the job summary instead. Any other API error still raises.
    """

    def __init__(self, *, fork: bool) -> None:
        self.fork = fork
        self.read_only = False

    def __call__(self, what: str, fn: Callable[..., object], *args: object) -> bool:
        if self.read_only:
            return False
        try:
            fn(*args)
        except GitHubError as exc:
            if exc.status != _READ_ONLY_STATUS:
                raise
            self.read_only = True
            why = "a fork PR's token is read-only" if self.fork else "the token is read-only"
            print(
                f"deputy: cannot {what} (HTTP {exc.status}; {why}). Running the checks "
                "without writing to the PR; the review goes to the job summary."
            )
            return False
        return True


def pr_review(
    event: dict,
    client: GitHubClient,
    *,
    has_source_key: bool,
    secrets_withheld_from: str = "",
    marker: str = MARKER,
    config_file: str = "pyproject.toml",
    default_label: str = DEFAULT_LABEL,
    ensure_labels: bool = True,
    version_line_fn: Callable[[BumpDecision], str] | None = None,
    seed_fn: Callable[[str], None] | None = None,
    set_output_fn: Callable[[str, str], None] | None = None,
    packages: Sequence[Package] = (),
    package_lines_fn: Callable[[BumpDecision, str, Sequence[Package]], str] | None = None,
    summary_fn: Callable[[str], None] | None = None,
) -> int:
    """Run the PR-review checks, post/refresh the sticky comment, set review_ok.

    Reads the PR from a ``pull_request`` payload (or a legacy
    ``pull_request_target`` one; the PR object is the same). Under
    ``pull_request`` a fork PR gets a read-only token: the first write GitHub
    refuses (403) switches deputy to read-only, the checks still run and still
    pass or fail, and the comment body is written to the job summary
    (``summary_fn``, default ``$GITHUB_STEP_SUMMARY``) and the log instead.

    With ``packages`` (``[[release.packages]]``) the version bullet becomes one line
    per package the PR's files touch, each with the version and tag it would get.

    ``secrets_withheld_from`` names whose runs GitHub withholds secrets from when
    this is one of them; a missing SOURCE_KEY is then reported as not checked.

    ``default_label`` is the release-* label applied when the PR carries none —
    the repo's configured default (``[pr_review].default_label``), falling back
    to ``release-auto``. Because it is only a stand-in, deputy also *removes* it
    again once an explicit release-* label appears alongside it: two release-*
    labels mean no release is cut at all, so leaving its own default behind is
    how deputy would quietly suppress the release it exists to arrange. Two
    explicit labels are left alone and still fail the check, and so is a near miss of
    a release-* label (``release-skipp``). Any other release-* label deputy does not
    know only gets a warning in the comment.

    Returns 0 when the checks pass, 1 when they fail (so the workflow step goes red).
    """
    version_line_fn = version_line_fn or (lambda d: version_line_for(d, config_file))
    seed_fn = seed_fn or seed_title_commit
    set_output_fn = set_output_fn or _set_output
    summary_fn = summary_fn or _append_step_summary

    pr = parse_pull_request(event)
    write = _PrWriter(fork=is_fork_pull_request(event))

    # Labels come from the API, not from the event payload.
    #
    # The payload's label list is a snapshot frozen when the event fired, so a
    # label applied in the seconds afterwards can never appear in it, however
    # long this job takes to start. That is not a rare race — opening a PR and
    # then labelling it is the ordinary shape of `gh pr create` followed by
    # `gh pr edit --add-label`, and of every UI flow where the label is chosen
    # after the PR exists. Deputy would read "no release-* label", add its
    # default, and leave the PR carrying two of them: which releases nothing at
    # all, the exact outcome the default exists to prevent.
    #
    # Falling back to the payload keeps a transient API failure from turning a
    # review red. It is never worse than the old behaviour, which used the stale
    # list unconditionally.
    try:
        labels = list(client.list_labels(pr.number))
    except Exception as exc:  # any read failure degrades to the payload
        print(
            "deputy: could not read the PR's live labels; using the event payload's: "
            + " ".join(f"{type(exc).__name__}: {exc}".split())
        )
        labels = list(pr.labels)

    if ensure_labels:
        for name, color in LABEL_PALETTE.items():
            write("create labels", client.ensure_label, name, color)

    # Default a missing release-* label to the configured default (and reflect
    # it locally). Read-only, the label cannot be applied, but the decision is
    # still made as if it were -- tag-on-merge falls back to the same default.
    # A mistyped label gets no default: it has to be corrected on the PR.
    if not any(label in RELEASE_FORCE_FLAG or near_miss(label) for label in labels):
        write("label the PR", client.add_labels, pr.number, [default_label])
        labels.append(default_label)

    decision = decide_bump(labels, default_label)

    # Take that default back off again once an explicit label supersedes it.
    # The default is a fallback: the moment someone states a choice, deputy's
    # stand-in has to go, or the PR carries two release-* labels and releases
    # nothing at all. Removing it here is what makes "just add the label I
    # actually want" work, including after a remove-and-re-add of the real label
    # (which re-triggers the review with no labels at all, so the default comes
    # straight back). Only ever the repo's own default, never a second explicit
    # label.
    superseded = decision.superseded_default
    removed = False
    if superseded is not None and superseded in labels:
        removed = write("remove a label", client.remove_label, pr.number, superseded)
        labels.remove(superseded)

    checks = PrChecks(
        title_ok=title_ok(pr.title),
        label_ok=not decision.multiple and not decision.mistyped,
        has_source_key=has_source_key,
        secrets_withheld_from=secrets_withheld_from,
        mistyped_labels=decision.mistyped,
        unknown_labels=decision.unknown,
    )

    # The preview needs the title as a commit. Without it the answer would be about
    # the base branch, so say there is none; the checks do not depend on it.
    seeded = True
    try:
        seed_fn(pr.title)
    except Exception as exc:
        seeded = False
        print(f"deputy: could not commit the PR title for the version preview: {exc}")
    if not seeded and decision.release:
        version_line = UNKNOWN_VERSION_LINE
    elif packages:
        touched = touched_packages(packages, client.list_pr_files(pr.number))
        version_line = (package_lines_fn or package_version_lines)(decision, pr.title, touched)
    else:
        version_line = version_line_fn(decision)
    if superseded is None:
        note = None
    elif removed or not write.read_only:
        note = f"Removed the default `{superseded}` label — `{decision.label}` supersedes it."
    else:
        note = (
            f"The default `{superseded}` label should be removed — `{decision.label}` "
            "supersedes it (deputy could not remove it with a read-only token)."
        )
    body = marker + "\n" + render_body(checks, version_line, note=note)

    if SILENCE_LABEL not in labels:
        write("comment on the PR", upsert_sticky_comment, client, pr.number, marker, body)

    if write.read_only:
        # The comment could not be posted; leave the review where a reader of
        # the run will find it, rather than nowhere.
        summary = render_body(checks, version_line, note=note)
        print(summary)
        summary_fn(f"## deputy pr-review (PR #{pr.number})\n\n{summary}\n")

    set_output_fn("review_ok", "true" if checks.ok else "false")
    return 0 if checks.ok else 1


#: The identity semantic-release commits as: its own default ``commit_author``
#: (``semantic-release <semantic-release>``) and the ``git config user.name``
#: deputy's workflow templates set before tag-on-merge.
RELEASE_COMMIT_AUTHOR = "semantic-release"

#: How often, and how far apart, to ask GitHub for a pushed commit's PR before
#: concluding there is none. The association is normally there by the time the
#: push workflow starts; the retries cover the odd case where it lags.
PR_LOOKUP_ATTEMPTS = 3
PR_LOOKUP_DELAY_S = 5.0


def is_release_commit(author_name: str, author_email: str) -> bool:
    """Was this commit made by semantic-release (i.e. by deputy's own release)?"""
    name = author_name.strip().lower()
    email = author_email.strip().lower()
    return name == RELEASE_COMMIT_AUTHOR or email.split("@", 1)[0] == RELEASE_COMMIT_AUTHOR


def merged_pr_for_push(
    event: dict,
    client: GitHubClient,
    *,
    sleep_fn: Callable[[float], None] | None = None,
    attempts: int = PR_LOOKUP_ATTEMPTS,
    delay: float = PR_LOOKUP_DELAY_S,
    summary_fn: Callable[[str], None] | None = None,
) -> PullRequestEvent | None:
    """The merged PR whose merge produced the pushed commit, or None (with a log line).

    Found with ``GET /commits/{sha}/pulls``, keeping only a PR that is merged and
    whose ``merge_commit_sha`` *is* the pushed sha -- a squash, merge or rebase
    merge all report the commit that landed on main there. An open PR whose
    branch merely contains the commit is never mistaken for it.

    The release-loop guard. semantic-release pushes its version commit to main
    with the SOURCE_KEY deploy key, and a deploy-key push *does* start push
    workflows, so tag-on-merge runs again on its own release commit. Two
    independent checks make that run a no-op:

    1. the head commit is authored by ``semantic-release`` -- recognised from the
       payload, before any API call;
    2. failing that, the commit has no merged PR whose merge commit it is (a
       release commit is a direct push), so there is nothing to release.

    The same no-PR rule makes direct pushes and bot commits release nothing. That is
    legitimate, so it is reported as a notice, not a warning.
    """
    sleep_fn = sleep_fn or _sleep
    push = parse_push(event)
    if push.deleted or not push.sha or set(push.sha) == {"0"}:
        print("Push deleted the branch; nothing to release.")
        return None
    if is_release_commit(push.author_name, push.author_email):
        print(
            f"{push.sha[:12]} is a release commit by {push.author_name or push.author_email}; "
            "nothing to release (release-loop guard)."
        )
        return None

    for attempt in range(1, attempts + 1):
        for pr in client.list_commit_pulls(push.sha):
            if pr.get("merged_at") and pr.get("merge_commit_sha") == push.sha:
                found = parse_pull_request({"pull_request": pr})
                print(f"{push.sha[:12]} is the merge of PR #{found.number}: {found.title}")
                return found
        if attempt < attempts:
            sleep_fn(delay)
    annotate(
        "notice",
        f"No merged pull request is associated with {push.sha[:12]} (a direct push, a bot "
        "commit or a release commit); nothing to release.",
        summary_fn=summary_fn,
    )
    return None


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


def _tags_or_error() -> frozenset[str] | Exception:
    try:
        return list_tags()
    except Exception as exc:  # reported after the release, which it must not stop
        return exc


def _warn_if_nothing_released(
    tags_before: frozenset[str] | Exception,
    pr: PullRequestEvent,
    flag: str,
    *,
    config_file: str,
    summary_fn: Callable[[str], None] | None,
) -> None:
    """Warn when a release run that exited 0 made no tag although one was asked for.

    The release has already happened (or not) by now, so whatever goes wrong here is
    logged and dropped: it must never turn a finished release into a failed job.
    """
    try:
        if isinstance(tags_before, Exception):
            raise tags_before
        reason = why_no_release(
            tags_before,
            flag=flag,
            title=pr.title,
            merge_sha=pr.merge_commit_sha,
            config_file=config_file,
        )
        if reason:
            annotate("warning", f"No release for PR #{pr.number}: {reason}.", summary_fn=summary_fn)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        print(f"deputy: could not check whether a release was made: {' '.join(detail.split())}")


#: Force flags from the lowest level to the highest; None releases nothing.
_LEVELS = (None, "--patch", "--minor", "--major")


def _level(flag: str | None) -> str:
    return flag.removeprefix("--") if flag else "none"


def _finish_released(
    asked: Sequence[tuple[Package, str | None]],
    pr: PullRequestEvent,
    client: GitHubClient | None,
    run_id: str | None,
    summary_fn: Callable[[str], None] | None,
) -> dict[str, str | None]:
    """On a re-run: what release tags that contain the merge leave to do.

    ``asked`` pairs what is released with the level the PR asks for. The result maps
    each name such a tag was found for to the level to release at now, or to None when
    it is finished:

    * A tag this run made (its release commit names ``run_id``): the run failed after
      pushing it, typically while creating the GitHub Release. Only a missing Release
      is still created.
    * Only tags other runs made, which started from a tip that had this merge: finished
      if they gave at least the level asked for, else released at that level.
    * A tag that doesn't tell its run: it may be this run's, and a second bump can't be
      taken back. So it is treated as such, with a warning if it gave less.

    Every Release is looked up before the first one is created, and all of this
    happens before any bump. git and API errors propagate: going on after one could
    release the merge a second time.
    """
    result: dict[str, str | None] = {}
    finish: list[tuple[Package, str, bool, bool]] = []
    for package, flag in asked:
        what = f"{package.name}: " if package.name else ""
        tags = release_tags_containing(pr.merge_commit_sha or "HEAD", package.tag_format)
        if not tags:
            continue
        result[package.name] = None
        message = package.overrides.get("commit_message", RELEASE_DEFAULTS["commit_message"])
        run_ids = {tag: release_run_id(tag, package.tag_format, message) for tag in tags}
        own = [tag for tag in tags if run_id and run_ids[tag] == run_id]
        unknown = [tag for tag in tags if run_id is None or run_ids[tag] is None]
        given = level_given(tags, package.tag_format)
        too_low = _LEVELS.index(given) < _LEVELS.index(flag)
        if own or unknown:
            tag = (own or unknown)[0]
            missing = client is not None and not client.has_release(tag)
            finish.append((package, tag, missing, tag == tags[-1]))
            if too_low and not own:
                annotate(
                    "warning",
                    f"{what}PR #{pr.number} asks for a {_level(flag)} release, but the release "
                    f"that contains it, {tags[-1]}, has a lower level ({_level(given)}). Which run "
                    f"made {tag} is not known, so this re-run does not bump.",
                    summary_fn=summary_fn,
                )
        elif too_low:
            print(
                f"{what}{tags[-1]} by another run contains PR #{pr.number}, but not at the "
                f"level it asks for; releasing a {_level(flag)}."
            )
            result[package.name] = flag
        else:
            print(
                f"{what}PR #{pr.number} is already released in {tags[-1]} by another run; "
                "this re-run does not bump."
            )

    for package, tag, missing, latest in finish:
        what = f"{package.name}: " if package.name else ""
        print(f"{what}PR #{pr.number} is already released in {tag}; this re-run does not bump.")
        if client is None:
            annotate(
                "warning",
                f"{what}{tag} already contains PR #{pr.number}. Its GitHub Release may be "
                "missing: this event gives no API access to look.",
                summary_fn=summary_fn,
            )
        elif missing:
            client.create_release(
                tag,
                tag,
                release_notes(pr.title, pr.number, pr.html_url or None),
                prerelease="-" in (tag_version(tag, package.tag_format) or ""),
                latest=latest,
            )
            print(f"{what}created the missing GitHub Release for {tag}.")
    return result


def tag_on_merge(
    event: dict,
    *,
    config_file: str = "pyproject.toml",
    default_label: str = DEFAULT_LABEL,
    version_json: Sequence[str] = (),
    release_fn: Callable[[str | None], int] | None = None,
    packages: Sequence[Package] = (),
    client: GitHubClient | None = None,
    changed_files_fn: Callable[[str | None], list[str]] | None = None,
    package_release_fn: Callable[[Package, str, object], int] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    summary_fn: Callable[[str], None] | None = None,
    rerun: bool = False,
    run_id: str | None = None,
) -> int:
    """On a merged PR, run semantic-release to tag/release per the release label.

    Two event shapes are accepted:

    * ``push`` to main (the current workflow template): the PR is looked up from
      the pushed commit -- see :func:`merged_pr_for_push`, which is also where the
      release-loop guard lives. A push that no merged PR produced (a direct push,
      a bot commit, deputy's own release commit) releases nothing and exits 0.
      Needs ``client``.
    * ``pull_request_target`` ``closed`` (older pins' workflows): the PR comes
      from the payload, as before.

    With ``packages`` (``[[release.packages]]``, see :mod:`deputy.packages`) each
    package the PR touched is released on its own, at the label's level
    or -- under ``release-auto`` -- the level the PR title asks for. ``client``
    creates their GitHub Releases. Packages are released one after another and the
    first failure stops the rest.

    A PR with no release-* label (pr-review never ran, or the label was removed)
    falls back to the same configured ``default_label`` the review flow applies.
    A PR that merged still carrying the default *next to* an explicit label
    releases at the explicit label's level: the same supersession rule the review
    flow applies, repeated here so a PR that merged before the review could tidy
    it up still releases instead of silently doing nothing.

    ``version_json`` are ``[release].version_json`` paths — JSON files (npm
    ``package.json`` / ``package-lock.json``) whose own version deputy writes
    itself, since semantic-release's regex mechanism would rewrite every
    dependency in a lockfile. Empty by default, so a repo that declares none
    behaves exactly as before.

    ``rerun`` says this is a re-run of an earlier attempt of workflow run ``run_id``.
    What that attempt released is then not bumped again, nor what another run released
    at the level this PR asks for, see :func:`_finish_released`; packages the earlier
    attempt did not get to are released as usual. A first attempt never looks, also when
    an earlier queued run's tag already contains its commit.

    When a release was asked for and none was cut, the reason is shown as a
    ``::warning::`` annotation and a job summary line (``summary_fn``, default
    ``$GITHUB_STEP_SUMMARY``) -- see :mod:`deputy.no_release`. It never changes the
    return code.

    Returns the release subprocess's return code, or 0 when nothing is released.
    """
    release_fn = release_fn or (
        lambda flag: run_release(config_file, flag, version_json=version_json)
    )

    if is_push_event(event):
        if client is None:
            raise ValueError("tag_on_merge on a push event needs a GitHub client")
        found = merged_pr_for_push(event, client, sleep_fn=sleep_fn, summary_fn=summary_fn)
        if found is None:
            return 0
        pr = found
    elif not event.get("pull_request"):
        annotate(
            "warning",
            "The event carries no pull request (it is neither a push nor a pull request "
            "event); nothing to release.",
            summary_fn=summary_fn,
        )
        return 0
    else:
        pr = parse_pull_request(event)
        if not pr.merged:
            print("PR is not merged; nothing to do.")
            return 0

    decision = decide_bump(pr.labels, default_label)
    if decision.unknown:
        print(f"Not a release label deputy knows, ignored: {', '.join(decision.unknown)}.")
    if decision.mistyped:
        effect = "" if decision.multiple else f"; it counts as {decision.label}"
        annotate(
            "warning",
            f"PR #{pr.number} merged with a release label deputy does not know, which is "
            f"ignored: {', '.join(decision.mistyped)}{effect}.",
            summary_fn=summary_fn,
        )
    if decision.multiple:
        explicit = [label for label in decision.present if label != default_label]
        annotate(
            "warning",
            f"No release for PR #{pr.number}: it merged with more than one release-* label "
            f"({', '.join(explicit)}).",
            summary_fn=summary_fn,
        )
    if not decision.release:
        print(f"No release ({decision.reason}).")
        return 0

    if packages:
        if package_release_fn is None:
            if client is None:
                raise ValueError(
                    "tag_on_merge with packages needs a GitHub client for the Releases"
                )
            release_client = client

            def package_release_fn(package, flag, pr):
                return run_package_release(
                    package,
                    flag,
                    title=pr.title,
                    number=pr.number,
                    url=pr.html_url or None,
                    create_release_fn=release_client.create_release,
                )

        # The merge commit's own diff, plus the list the PR comment is made from: a
        # rebase merge's last commit is not the whole PR. Either one failing raises.
        files = list((changed_files_fn or changed_files)(pr.merge_commit_sha or None))
        if client is not None:
            files += client.list_pr_files(pr.number)
        touched = touched_packages(packages, files)
        if not touched:
            print("No package changed by this PR; nothing to release.")
            return 0
        due: list[tuple[Package, str]] = []
        for package in touched:
            flag = package_flag(decision.flag, pr.title, package)
            if flag is None:
                print(f"{package.name}: no release (the title {pr.title!r} asks for none).")
            else:
                due.append((package, flag))
        if rerun:
            left = _finish_released(due, pr, client, run_id, summary_fn)
            due = [(package, flag) for package, flag in due if left.get(package.name, flag)]
        for package, flag in due:
            rc = package_release_fn(package, flag, pr)
            if rc:
                return rc
        return 0

    flag = decision.flag
    if rerun:
        settings = release_settings(config_file)
        settings["tag_format"] = release_tag_format(settings)
        repository = Package(name="", path="", overrides=settings, changelog_file="")
        asked = package_flag(flag, pr.title, repository)
        left = _finish_released([(repository, asked)], pr, client, run_id, summary_fn)
        if "" in left:
            # Forced under release-auto too: semantic-release finds no commit to release
            # when a tag contains them all.
            flag = left[""]
            if flag is None:
                return 0

    print(f"Releasing (label={decision.label}, flag={flag or 'auto'}) …")
    tags_before = _tags_or_error()
    rc = release_fn(flag)
    if rc == 0:
        _warn_if_nothing_released(
            tags_before, pr, flag or "", config_file=config_file, summary_fn=summary_fn
        )
    return rc


def gitops_update(
    *,
    repo_dir: str,
    file: str,
    kind: str,
    image_path: str,
    image: str,
    push: bool = True,
    message: str | None = None,
    reader: Callable[[str], str] | None = None,
    writer: Callable[[str, str], None] | None = None,
    commit_fn: Callable[..., None] | None = None,
    set_image_fn: Callable[..., tuple[str, int]] = set_image,
) -> int:
    """Bump a container image reference in a checked-out gitops repo and push.

    Reads ``<repo_dir>/<file>``, sets the image at ``image_path`` for every doc
    of ``kind`` to ``image``, writes it back, then commits (and optionally
    pushes). All I/O is injected so the flow unit-tests without a real repo. The
    gitops repo is expected to be already checked out with push auth in place
    (the workflow's checkout step handles the deploy key).

    Returns 0 on success; raises if the kind/path don't match (fail loud rather
    than push an unchanged file). A file that is no valid YAML or UTF-8, or has no
    such manifest, is a ``ValueError`` that names it.

    When writing, committing or pushing fails, the file, the index and the branch are
    put back as they were before the error is raised. A commit that was not pushed
    would otherwise travel with the next push from this checkout, and a repeated run
    would find nothing left to commit and report success without having pushed.
    ``CheckoutNotRestoredError`` says that putting them back failed as well.
    """
    reader = reader or (lambda p: pathlib.Path(p).read_text(encoding="utf-8"))
    writer = writer or (lambda p, text: pathlib.Path(p).write_text(text, encoding="utf-8"))
    commit_fn = commit_fn or commit_and_push

    full = str(pathlib.PurePosixPath(repo_dir) / file)
    try:
        patched, matched = set_image_fn(reader(full), kind=kind, image_path=image_path, image=image)
    except (ValueError, YAMLError) as exc:
        raise ValueError(f"{file}: {exc}") from exc

    before = CheckoutState(repo_dir, file)
    try:
        writer(full, patched)
        print(f"Patched {matched} {kind} doc(s) in {file} -> {image}")
        commit_fn(
            repo_dir,
            [file],
            message or f"chore(gitops): set {kind} image to {image}",
            push=push,
        )
    except Exception as exc:
        try:
            before.restore()
        except (OSError, subprocess.CalledProcessError) as undo:
            raise CheckoutNotRestoredError(
                f"{exc}; and the change to {file} could not be taken back: {undo}"
            ) from exc
        raise
    return 0


def latest_upstream_version(
    client: GitHubClient, repo: str, pinned: str | None = None
) -> str | None:
    """Latest upstream version: the newest GitHub Release, else newest semver tag.

    Returns the raw tag string (e.g. ``"v1.2.3"``) or None when the upstream repo
    has neither a release nor a semver-shaped tag. Among tags, a pre-release counts
    only when ``pinned`` is one (tags are checked then too, as ``/releases/latest``
    skips pre-releases); what the forge calls the latest release always does.
    """
    release = client.latest_release(repo)
    if release is not None and not is_prerelease(pinned):
        return release.tag_name
    tag = pick_latest_tag(client.list_tags(repo), pinned)
    if release is not None and (
        tag is None
        or parse_version(release.tag_name) is None
        or not is_newer(tag, release.tag_name)
    ):
        return release.tag_name
    return tag


class _TargetWrites:
    """The writer one release-watch target gets: it remembers what it rewrote."""

    def __init__(
        self,
        repo_dir: str,
        writer: Callable[[str, str], None],
        restore_fn: Callable[[str, Sequence[str]], None],
    ) -> None:
        self._repo_dir = repo_dir
        self._writer = writer
        self._restore_fn = restore_fn
        self._paths: list[str] = []
        self._copies: dict[str, bytes] = {}

    def __call__(self, path: str, text: str) -> None:
        # Absolute, because git is run from repo_dir and `path` starts with it.
        full = os.path.abspath(path)
        if full not in self._paths:
            self._copies.update(uncommitted_copies(self._repo_dir, [full]))
            self._paths.append(full)
        self._writer(path, text)

    def undo(self) -> None:
        """Put the files this target wrote back, and no others."""
        if self._paths:
            self._restore_fn(self._repo_dir, self._paths)
            put_back(self._repo_dir, self._copies)


def release_watch(
    targets: list[dict],
    client: GitHubClient,
    *,
    repo_dir: str = ".",
    base: str = "main",
    dry_run: bool = False,
    reader: Callable[[str], str] | None = None,
    writer: Callable[[str, str], None] | None = None,
    commit_fn: Callable[..., bool | None] | None = None,
    upstream_client: GitHubClient | None = None,
    restore_fn: Callable[[str, Sequence[str]], None] | None = None,
) -> int:
    """For each watched target, open/update a PR bumping a pinned dependency.

    Per target: look up the upstream repo's latest release/tag, read the pinned
    version out of the consumer file, and if upstream is strictly newer, rewrite
    the pin, commit it to a per-target branch, and open a PR (or update the
    existing open one — idempotent by head branch). Up-to-date targets are no-ops.
    With ``dry_run`` the change is computed and printed but nothing is written,
    committed, or opened. All I/O is injected so this unit-tests without a repo or
    network. Returns 0 when every target succeeds, 1 if any of them failed (so the
    workflow step goes red).

    A target that fails -- an API error, a latest tag that is no version, a missing
    file, a git command, a pattern that matches nothing -- is reported by name and
    the remaining targets still run. The files it had rewritten are put back first,
    or the next target's branch would pick them up. A ``KeyError`` is a mistake in
    the configuration and still ends the run.

    ``client`` opens the PRs on the consumer repo; ``upstream_client`` (default:
    the same client) looks the upstream releases up. They differ when the two live
    on different forges -- PRs on a Forgejo gitops repo, releases on GitHub.

    Targets are independent: each one's branch starts from ``base``, so a run that
    bumps several of them produces several single-target PRs that can be reviewed
    and merged separately. ``commit_fn`` is handed ``base`` and is responsible for
    leaving the checkout there -- see :func:`deputy.gitutils.commit_to_branch`.
    When it returns ``False`` there was nothing to commit, so no branch was pushed:
    the target needs no PR and counts as up to date.
    """
    reader = reader or (lambda p: pathlib.Path(p).read_text(encoding="utf-8"))
    writer = writer or (lambda p, text: pathlib.Path(p).write_text(text, encoding="utf-8"))
    commit_fn = commit_fn or commit_to_branch
    upstream_client = upstream_client or client

    rc = 0
    for target in targets:
        writes = _TargetWrites(repo_dir, writer, restore_fn or git_restore)
        try:
            rc |= _watch_one(
                target,
                client,
                upstream_client,
                repo_dir=repo_dir,
                base=base,
                dry_run=dry_run,
                reader=reader,
                writer=writes,
                commit_fn=commit_fn,
            )
        except KeyError:
            writes.undo()
            raise
        except Exception as exc:
            writes.undo()
            print(f"[{target['name']}] error: {str(exc) or type(exc).__name__}")
            rc = 1
    return rc


def _watch_one(
    target: dict,
    client: GitHubClient,
    upstream_client: GitHubClient,
    *,
    repo_dir: str,
    base: str,
    dry_run: bool,
    reader: Callable[[str], str],
    writer: Callable[[str, str], None],
    commit_fn: Callable[..., bool | None],
) -> int:
    if target.get("image") is not None:
        return _watch_image(
            target,
            client,
            upstream_client,
            repo_dir=repo_dir,
            base=base,
            dry_run=dry_run,
            reader=reader,
            writer=writer,
            commit_fn=commit_fn,
        )

    name = target["name"]
    upstream = target["repo"]
    files = target_files(target)
    pattern = target["pattern"]

    # Read every file up front: a pattern that misses one of them is a config
    # error, and bailing before the first write keeps a multi-file target from
    # landing a half-done bump.
    texts: dict[str, str] = {}
    pinned: list[str] = []  # the oldest match of each file
    matches: dict[str, int] = {}
    for file in files:
        full = str(pathlib.PurePosixPath(repo_dir) / file)
        text = reader(full)
        found = find_all_pinned(text, pattern)
        if not found:
            print(
                f"[{name}] pattern did not match anything in {file}; skipping (check the pattern)"
            )
            return 1
        texts[file] = text
        pinned.append(oldest_version(found))
        matches[file] = len(found)

    # Compare against the oldest pin of all, so a drifted one is still caught up
    # rather than treated as up to date.
    current = oldest_version(pinned)
    latest = latest_upstream_version(upstream_client, upstream, current)
    if latest is None:
        reason = none_found(f"no upstream release or semver tag on {upstream}", current)
        print(f"[{name}] {reason}; skipping")
        return 0
    new_version = normalize_version(latest)
    if not is_newer(new_version, current):
        print(f"[{name}] up to date (pinned {current}, latest {new_version}); nothing to do")
        return 0

    branch = f"{target.get('branch_prefix', DEFAULT_BRANCH_PREFIX)}/{name}"
    title = fill_template(target.get("pr_title", DEFAULT_PR_TITLE), name=name, version=new_version)
    marker = MARKER_TEMPLATE.format(name=name)
    body = render_pr_body(name, current, new_version, upstream, marker)
    labels = list(target.get("labels", DEFAULT_LABELS))

    if dry_run:
        print(f"[{name}] would bump {current} -> {new_version} on {branch} (dry-run)")
        return 0

    edits = StagedEdits(repo_dir, files, unwritten=True)
    for file, was in zip(files, pinned, strict=True):
        new_text, count = replace_pinned(texts[file], pattern, new_version, only_older=True)
        if count == 0:
            print(f"[{name}] no pin in {file} is older than {new_version}; left as is")
            continue
        writer(str(pathlib.PurePosixPath(repo_dir) / file), new_text)
        left = matches[file] - count
        print(
            f"[{name}] patched {count} pin(s) in {file}: {was} -> {new_version}"
            + (f" ({left} not older, left as is)" if left else "")
        )
    message = f"chore({name}): bump {current} -> {new_version}"
    commit = functools.partial(
        commit_fn, repo_dir, branch, list(files), message, base=base, push=True
    )
    committed, body = _commit_naming_edits(commit, edits, name, branch, body)
    if committed is False:
        print(f"[{name}] nothing to commit: {base} already holds {new_version}; no PR asked for")
        return 0
    _open_or_update_pr(
        client, name=name, branch=branch, base=base, title=title, body=body, labels=labels
    )
    return 0


def _watch_image(
    target: dict,
    client: GitHubClient,
    upstream_client: GitHubClient,
    *,
    repo_dir: str,
    base: str,
    dry_run: bool,
    reader: Callable[[str], str],
    writer: Callable[[str, str], None],
    commit_fn: Callable[..., bool | None],
) -> int:
    """release-watch for an ``image`` target: containers by name, full image refs.

    Versions are compared only while every selected container runs a release of
    ``image``. A container on anything else -- a development build from another
    registry, a ``latest`` tag -- has no version to compare, so by default the PR
    puts it back on the latest release; ``on_other_image = "skip"`` leaves it. A
    container already on that release or a newer one keeps its reference.
    """
    name = target["name"]
    upstream = target["repo"]
    files = target_files(target)
    containers = image_target_containers(target)
    release_image = target["image"]

    # Read every file up front, as the pattern path does: a container that cannot
    # be found is a config error, and failing before the first write keeps a
    # multi-file bump whole.
    texts: dict[str, str] = {}
    running: list[tuple[str, str, str]] = []  # (file, container, image)
    for file in files:
        text = reader(str(pathlib.PurePosixPath(repo_dir) / file))
        found = container_images(text, containers)
        if not found:
            print(
                f"[{name}] no container named any of {containers} in {file}; "
                "skipping (check containers)"
            )
            return 1
        texts[file] = text
        running.extend((file, container, image) for container, image in found)
    missing = sorted(set(containers) - {container for _, container, _ in running})
    if missing:
        print(
            f"[{name}] container(s) {', '.join(missing)} found in no file; "
            "skipping (check containers)"
        )
        return 1

    template = target.get("tag_template", DEFAULT_TAG_TEMPLATE)
    pins = [release_pin(image, release_image, template) for _, _, image in running]
    released = [pin for pin in pins if pin is not None]
    pinned = oldest_version(released) if released else None
    latest = latest_upstream_version(upstream_client, upstream, pinned)
    if latest is None:
        reason = none_found(f"no upstream release or semver tag on {upstream}", pinned)
        print(f"[{name}] {reason}; skipping")
        return 0
    new_version = normalize_version(latest)
    tag = fill_template(template, version=new_version)
    new_ref = f"{release_image}:{tag}"
    if len(released) < len(pins):
        others = sorted(
            {image for (_, _, image), pin in zip(running, pins, strict=True) if not pin}
        )
        if target.get("on_other_image", DEFAULT_ON_OTHER_IMAGE) == "skip":
            print(
                f"[{name}] running {', '.join(others)}, not a release of {release_image}; "
                "skipping (on_other_image = skip)"
            )
            return 0
        current = ", ".join(others)
    else:
        current = oldest_version(released)
        if not is_newer(new_version, current):
            print(f"[{name}] up to date (running {current}, latest {new_version}); nothing to do")
            return 0

    branch = f"{target.get('branch_prefix', DEFAULT_BRANCH_PREFIX)}/{name}"
    title = fill_template(target.get("pr_title", DEFAULT_PR_TITLE), name=name, version=new_version)
    marker = MARKER_TEMPLATE.format(name=name)
    was = [f"`{file}` {container}: `{image}`" for file, container, image in running]
    body = render_image_pr_body(
        name,
        was,
        new_ref,
        upstream,
        marker,
        release_url=fill_template(target.get("release_url") or "", name=name, version=new_version),
        extra=target.get("pr_body") or "",
    )
    labels = list(target.get("labels", DEFAULT_LABELS))

    if dry_run:
        print(f"[{name}] would set {new_ref} (running {current}) on {branch} (dry-run)")
        return 0

    def keep(image: str) -> bool:
        pin = release_pin(image, release_image, template)
        return pin is not None and not is_newer(new_version, pin)

    edits = StagedEdits(repo_dir, files, unwritten=True)
    for file in files:
        new_text, count = set_container_images(texts[file], containers, new_ref, keep=keep)
        if count == 0:
            print(f"[{name}] no container image in {file} is older than {new_ref}; left as is")
            continue
        writer(str(pathlib.PurePosixPath(repo_dir) / file), new_text)
        print(f"[{name}] set {count} container image(s) in {file} to {new_ref}")
    message = f"chore({name}): set image to {new_ref}"
    commit = functools.partial(
        commit_fn, repo_dir, branch, list(files), message, base=base, push=True
    )
    committed, body = _commit_naming_edits(commit, edits, name, branch, body)
    if committed is False:
        print(f"[{name}] nothing to commit: {base} already holds {new_ref}; no PR asked for")
        return 0
    _open_or_update_pr(
        client,
        name=name,
        branch=branch,
        base=base,
        title=title,
        body=body,
        labels=labels,
        label_on_update=bool(target.get("label_on_update", True)),
    )
    return 0


def _commit_naming_edits(
    commit: Callable[[], bool | None], edits: StagedEdits, name: str, branch: str, body: str
) -> tuple[bool | None, str]:
    """Commit; returns the answer, and ``body`` naming the earlier edits it took along."""
    try:
        committed = commit()
    finally:
        # Also after an error: the commit may have been made, and pushed.
        edited = edits.committed_to(branch)
        if edited:
            print(edits_line(name, edited))
            body = name_edits(body, edited)
    return committed, body


def _open_or_update_pr(
    client: GitHubClient,
    *,
    name: str,
    branch: str,
    base: str,
    title: str,
    body: str,
    labels: list[str],
    label_on_update: bool = True,
) -> None:
    """Open the target's PR, or update the open one on the same head branch.

    Without ``label_on_update`` an open PR keeps the labels it has.
    """
    existing = client.find_open_pr(branch)
    if existing is not None:
        client.update_pull_request(existing.number, title=title, body=body)
        number = existing.number
        print(f"[{name}] updated existing PR #{number}")
    else:
        pr = client.create_pull_request(head=branch, base=base, title=title, body=body)
        number = pr.number
        print(f"[{name}] opened PR #{number}")

    if labels and (existing is None or label_on_update):
        client.add_labels(number, labels)


def create_sshkey(
    *,
    cli_email: str | None,
    key_dir: pathlib.Path,
    state_path: pathlib.Path,
    print_private: bool,
    load_email: Callable[[pathlib.Path], str | None],
    save_email: Callable[[pathlib.Path, str], None],
    exists: Callable[[pathlib.Path], bool],
    make_dir: Callable[[pathlib.Path], None],
    runner: Callable[[list[str]], object],
    read_text: Callable[[pathlib.Path], str],
) -> dict:
    """Generate a passphrase-less ed25519 key, remembering the email for next time.

    Resolves the email (``cli_email`` wins, else the remembered one), picks a
    unique filename under ``key_dir``, runs ssh-keygen, and persists the email.
    Returns the email (and whether it came from the flag or the store), the
    private/public key paths, and the public key text; the private key text is
    included only when ``print_private`` is set. Every side effect is injected.
    """
    stored = load_email(state_path)
    email = resolve_email(cli_email, stored)
    priv = unique_path(key_dir, key_basename(email), exists)
    pub = pathlib.Path(str(priv) + ".pub")

    make_dir(priv.parent)
    runner(keygen_argv(priv, email))
    save_email(state_path, email)

    result = {
        "email": email,
        "email_source": "flag" if cli_email else "remembered",
        "private_key_path": str(priv),
        "public_key_path": str(pub),
        "public_key": read_text(pub).strip(),
    }
    if print_private:
        result["private_key"] = read_text(priv)
    return result
