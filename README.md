# deputy

Your repo's CI deputy — PR checks, release tagging, and gitops image bumps as
testable Python, not logic buried in Actions YAML. Workflows `pip install`
deputy and call `deputy <command>`; the logic runs and is tested **locally**
instead of by pushing commits and reading Actions logs.

```sh
pip install "deputy @ git+https://github.com/Krande/deputy.git@v0.13.1"
```

### Use it as a GitHub Action

In a workflow, prefer the action over the three steps it replaces — the ref
**is** the pin:

```yaml
- uses: Krande/deputy@v0.13.1
  with:
    command: pr-review
    github-token: ${{ secrets.GITHUB_TOKEN }}
    has-source-key: ${{ secrets.SOURCE_KEY != '' }}
```

```yaml
- uses: Krande/deputy@v0.13.1
  with:
    command: tag-on-merge
    github-token: ${{ secrets.GITHUB_TOKEN }}
```

Flag-taking commands pass them through `args`:

```yaml
- uses: Krande/deputy@v0.13.1
  with:
    command: release-watch
    args: --all
    github-token: ${{ secrets.GITHUB_TOKEN }}
```

`args` is split into words at spaces and line breaks, with quotes and backslashes
as in a shell, but no shell reads it: `$VAR`, `$(...)`, backticks, globs, `~`, `;`,
`|` and redirects reach deputy as plain text. To insert a value, use a `${{ }}`
expression: `--summary "${{ github.step_summary }}"` instead of
`--summary "$GITHUB_STEP_SUMMARY"`.

Leaving an optional input (`github-token`, `has-source-key`, `config`, `marker`,
`default-label`) out keeps the matching variable from the job's `env:`; passing
the input overrides it.

Why this and not `pip install` in a `run:` step:

* **One version per call site, where tooling can see it.** A version inside a
  `run:` string is invisible to Dependabot's `github-actions` ecosystem, which
  reads `uses:`. It is also easy to bump in one workflow and miss another —
  adacpp ran two different deputies from one commit that way.
* **deputy itself needs no package index.** The action installs it from its own
  checkout; only its dependencies come from PyPI.
* `github-token` is set as **both** `GITHUB_TOKEN` and `GH_TOKEN`, because
  `pr-review` reads the first and `tag-on-merge` the second; callers should not
  have to know that.

The action installs deputy with the exact dependency versions in
`constraints.txt`, so a pinned ref always installs the same tested set;
dependency updates arrive only with a new deputy version. Other ways of
installing (pip from git, `pixi global`) resolve the ranges in `pyproject.toml`.
With pip, add `-c constraints.txt` from a checkout to get the same set.

The action does not check out your repository — add `actions/checkout` before
it, with whatever `ref`/`fetch-depth` the command needs (`tag-on-merge` needs
full history and the SSH deploy key). The two complete workflows are under
[Workflows](#workflows-pr-review-and-tag-on-merge).

## Workflows: pr-review and tag-on-merge

`pr-review` runs on **`pull_request`** and `tag-on-merge` on **`push`** to main.
Neither uses `pull_request_target`, which GitHub blocks on public repositories by
default (runs end in `startup_failure`). This needs deputy **v0.12.0 or later**;
older releases only read a `pull_request_target` payload for `tag-on-merge`.
Newer deputy still accepts the old `pull_request_target` workflows unchanged, so
repos can move their workflows and their pin independently.

```yaml
# .github/workflows/pr-review.yaml
name: Review Pull Request
on:
  pull_request:
    types: [opened, synchronize, edited, labeled, unlabeled, reopened]
    branches: [main]

permissions:
  contents: read
  pull-requests: write

concurrency:
  group: pr-review-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  pr-review:
    name: Check Pull Request
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.base.ref }}   # the base branch, not the PR
          fetch-depth: 0
      - uses: Krande/deputy@v0.13.1
        with:
          command: pr-review
          github-token: ${{ secrets.GITHUB_TOKEN }}
          has-source-key: ${{ secrets.SOURCE_KEY != '' }}
```

```yaml
# .github/workflows/tag-on-pr-merge.yaml
name: Create Tag on PR Merge
on:
  push:
    branches: [main]

permissions:
  contents: write
  pull-requests: read

concurrency:
  group: release-main
  cancel-in-progress: false
  queue: max                        # keep every pending run, not only the newest

jobs:
  tag:
    name: Tag release
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.ref_name }}   # main's tip, so queued runs stack
          fetch-depth: 0
          ssh-key: ${{ secrets.SOURCE_KEY }}
      - run: |
          git config user.name "semantic-release"
          git config user.email "semantic-release@users.noreply.github.com"
      - uses: Krande/deputy@v0.13.1
        with:
          command: tag-on-merge
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

**pr-review on `pull_request`.** Check out the **base** branch
(`github.event.pull_request.base.ref`): under `pull_request` the default checkout
is the PR's merge ref, a detached HEAD the version preview cannot run on. On a
same-repo PR deputy comments and labels as before. A **fork** PR (and a
Dependabot PR) gets a read-only `GITHUB_TOKEN`: the first write GitHub refuses
with a 403 switches deputy to read-only, the checks still run and still pass or
fail the job, and the review is written to the job summary instead of a comment. A
label-less fork PR is judged as if it carried the default label — the same
default `tag-on-merge` applies when it merges.

GitHub does not pass Actions secrets to fork PR or Dependabot runs either, so
`has-source-key` is `false` there even when the repo has the key. deputy then says
`SOURCE_KEY` was not checked rather than not set. The release is unaffected:
`tag-on-merge` runs on the push to main, not in the PR's run.

The next version in the comment is a preview: deputy commits the PR title in the
job's checkout and asks semantic-release. If that commit fails, the comment says the
next version could not be determined; the checks and the job's result are unaffected.

**tag-on-merge on `push`.** deputy looks the pushed commit's PR up
(`GET /repos/{owner}/{repo}/commits/{sha}/pulls`) and takes the merged PR whose
`merge_commit_sha` is that commit — squash, merge and rebase merges all report
the commit that landed. It then reads that PR's live labels and releases exactly
as before. A push no merged PR produced — a direct push, a bot commit — releases
nothing and exits 0 with a `::notice::` saying so.

**A green run that released nothing says why.** When a merge asked for a release
and none was cut, `tag-on-merge` still exits 0, and adds a `::warning::` annotation
and a job summary line with the reason:

- under `release-auto`, the PR title asks for a release (`fix: …`) but no commit
  since the last release does, typically because the squash commit's subject was
  edited and differs from the title;
- the checked-out branch matches no `[release].branches` entry, also with a forced
  level;
- the PR merged with more than one explicit `release-*` label;
- the event carries no pull request at all (a `workflow_dispatch` run, say).

Whether a release was made is read from the repository's tags before and after the
run. A `chore:` PR under `release-auto`, and a queued run whose commit an earlier run
already released, are normal and not warned about. With `[[release.packages]]` only
the last two reasons apply. If the check itself fails, that is logged and the
release's result stands.

**Re-running a release job finishes it.** A run can fail after its tag was pushed,
say while creating the GitHub Release, or before, because main moved. On a re-run
(`GITHUB_RUN_ATTEMPT` above 1) deputy first looks for release tags that already
contain the merge commit, by the repository's `tag_format` or each package's own:

- **This run made the tag**: nothing is bumped again. Its GitHub Release is created if
  it is missing, with the PR as its notes.
- **Another run made it**, starting from a main that already had this merge: if that
  gave at least the level this PR asks for, nothing is bumped. If it gave less (a
  patch, where this PR is a major), deputy releases now at the level asked for. The
  changes themselves stay listed under the earlier version.
- **It can't be told** (a tag from before deputy wrote the trailer below, a
  release without a version commit, or a `DEPUTY_CONFIG` file): treated as this run's
  own, with a warning if it gave less than the PR asks for.

Packages the earlier attempt did not get to are released as usual. If GitHub cannot
say whether the Release exists, the job fails before anything is bumped. The old
`pull_request_target` workflow without packages has no API access here, so there
deputy only warns that the Release may be missing. A first attempt never does any
of this.

**The `Deputy-Run-Id` trailer.** To know its own release, `tag-on-merge` ends the
release commit's message with a git trailer that holds `GITHUB_RUN_ID`, also after a
`commit_message` of your own:

```
1.4.0

Automatically generated by python-semantic-release

Deputy-Run-Id: 1234567890
```

Anything that compares the whole message has to allow for it; the subject is unchanged
(`git log --format=%s`). Without a numeric `GITHUB_RUN_ID`, or with a config file from
`DEPUTY_CONFIG`, the message is left as it is.

**The release loop.** semantic-release pushes its version commit to main with the
deploy key, and a deploy-key push *does* start push workflows, so `tag-on-merge`
runs again on its own release commit. Two independent guards make that run a
no-op: the commit is authored by `semantic-release` (recognised from the payload,
before any API call), and no merged PR has it as its merge commit. Tag pushes do
not match `branches: [main]`, so they never start it. Keep the fixed
`release-main` concurrency group with `cancel-in-progress: false`, and check out
the branch rather than the pushed sha: a queued run then starts from main's tip,
on top of the previous run's release commit, and its own push fast-forwards.

**Merges in quick succession.** Keep `queue: max` in that concurrency group too.
By default GitHub holds only *one* pending run per group, and a newer one cancels
it: with three quick merges the second run is cancelled and its PR's release label
is never read. `queue: max` keeps up to 100 pending runs (any beyond that are
cancelled); it cannot be combined with `cancel-in-progress: true`. **A workflow
copied from an earlier version of this template lacks the line: add `queue: max`
to it.** Upgrading deputy does not change your workflow file.

### Install it as a global CLI

To call `deputy` from any directory, install it globally with pixi — deputy ships
a [pixi-build](https://pixi.sh/latest/build/) manifest, so one command builds and
installs it (its runtime deps come from conda-forge):

```sh
pixi global install deputy --git https://github.com/Krande/deputy.git --tag v0.13.1
```

pixi builds deputy from source under its cache dir during that install. If you'd
rather the build (and cache) live somewhere specific, point `PIXI_CACHE_DIR` there
first — pixi puts its build workspace under it:

```sh
export PIXI_CACHE_DIR=/path/to/pixi-cache      # PowerShell: $env:PIXI_CACHE_DIR = "D:\pixi-cache"
# (RATTLER_CACHE_DIR takes the same value if you want the resolver cache there too)
```

Prefer a prebuilt install with no from-source build? Install it as a
[uv](https://docs.astral.sh/uv/) tool instead — uv itself installs via pixi:

```sh
pixi global install uv
uv tool install "deputy @ git+https://github.com/Krande/deputy.git@v0.13.1"
uv tool update-shell          # one-time: add uv's tool dir to PATH, then reopen the shell
```

## Commands

| Command | What it does |
|---|---|
| `deputy pr-review` | Check a PR (conventional title + exactly one of the five `release-*` labels, none mistyped), compute the next version for information, post/update one sticky comment, set the `review_ok` output, exit non-zero if a check fails. |
| `deputy tag-on-merge` | On a push to main, find the merged PR that produced it (or read a legacy `pull_request_target` payload), then run [python-semantic-release](https://python-semantic-release.readthedocs.io/) per the release label to bump the version, tag `vX.Y.Z`, push it, and cut a GitHub Release. |
| `deputy gitops-update` | Bump a container image reference in a gitops YAML file (comment-preserving, matching a k8s `kind`) and commit + push. |
| `deputy release-watch` | On a schedule, check watched upstream repos for a newer release/tag than the version pinned in this repo, and open (or update) a PR bumping the pin. |
| `deputy sshkey` | Generate a passphrase-less ed25519 SSH key (e.g. a CI deploy key), remembering the email so it auto-fills next time, into a unique filename. `--print` also dumps the private key for pasting into a secret. |

### sshkey

Create a deploy key without memorising `ssh-keygen` flags. The email is
remembered (in `~/.config/deputy/sshkey.json`) and reused when you omit `--email`,
and the filename is made unique so repeat runs never clobber an earlier key.

```sh
deputy sshkey --email dev@example.com          # writes ~/.ssh/deputy_ed25519_dev_at_example_com[.pub]
deputy sshkey                                   # reuses the remembered email
deputy sshkey --out ./keys --print              # custom dir; also prints the private key to paste into a CI secret
```

The **public** key is printed to register as a repo Deploy key; add `--print` to
also print the **private** key (the value for the consumer's Actions secret).

### gitops-update

Declarative (targets from `deputy.toml`, only the tag changes per run):

```sh
deputy gitops-update --target web-app-beta --tag sha-abc-42   # one target
deputy gitops-update --all --tag sha-abc-42                       # every target
```

A target that fails (a missing file, no matching manifest, a refused push) is named
on stderr with the reason and leaves nothing behind in the checkout, neither a changed
file nor an unpushed commit; the other targets still run, and the exit code is 1.

Ad-hoc (everything on the command line, no `deputy.toml`):

```sh
deputy gitops-update \
  --repo-dir gitops --file cluster/app-deployment.yaml \
  --kind Deployment --image-path spec.template.spec.containers.0.image \
  --image ghcr.io/owner/app:1.2.3
```

Patches only the image line (ruamel round-trip preserves comments, key order,
and indentation), for every document whose top-level `kind` matches. Fails loud
if the kind/path don't match rather than pushing an unchanged file. The gitops
repo is expected to be already checked out with push auth in place (the
workflow's checkout step handles the deploy key), the same way `tag-on-merge`
relies on the checkout's `SOURCE_KEY`.

### release-watch

Keep a dependency pinned to an upstream repo's latest release, automatically. On
a schedule, deputy checks each watched target's upstream for a newer
release/tag than the version currently pinned in your repo, and opens a PR that
bumps the pin. Targets live in `deputy.toml` (see below).

```sh
deputy release-watch --all                      # check every [[release_watch]] target
deputy release-watch --target some-lib          # just one (repeatable)
deputy release-watch --all --dry-run            # compute + print, open nothing
deputy release-watch --all --base develop       # PRs target a non-default base branch
```

Per target deputy:

1. Looks up the upstream repo's **latest GitHub Release**, falling back to its
   highest **semver tag** when no release is published. Pre-release tags
   (`2.0.0-rc1`) are skipped, unless the version you pin is itself a pre-release:
   then it moves to the highest version, a newer pre-release or the final one.
2. Reads the currently-pinned version out of your file via a **regex with one
   capture group** (group 1 is the version). Every match in every file of the
   target counts, and the *oldest* is the current pin.
3. If upstream is strictly newer (semver compare, leading `v` and pre-releases
   handled), rewrites **only** the captured span of each older match, commits it
   to a per-target branch (`<branch_prefix>/<name>`), pushes, and opens a PR.

It is **idempotent**: the PR is keyed to the per-target head branch, so a later
run that finds a still-newer release updates the same PR instead of opening a
duplicate. Up-to-date targets are no-ops. A pattern that matches nothing fails
loud (non-zero exit) rather than silently doing nothing.

**One failing target does not stop the others.** An API error, a latest tag that is
no version (`nightly`), a missing file or a failed git command is printed with the
target's name, the remaining targets and groups still run, and the exit status is 1.
Files the failed target had already rewritten are put back, so its changes cannot
end up in the next target's PR. If git cannot leave a target's commit again, the
targets after it are refused instead of being built on top of it. A mistake in `deputy.toml` itself (a missing or
contradictory key) still ends the run.

**Uncommitted edits.** What is staged before the run goes into the first commit made.
A file edited again after staging is committed as staged, and the later edit stays in
the checkout. Edits in the files a target rewrites are committed with the bump. The log
and the PR body name the files whose edits a commit took along.

**One pin in several files.** Where the same pattern has to be bumped across
more than one file, give the target a `files` list instead of `file`: all of
them are rewritten, committed and opened as **one** PR, so pins that must move
in lockstep cannot end up split across PRs that merge at different times. If
the pins have drifted apart, within one file or across several, the comparison
uses the *oldest*, so one left behind is still caught up; a pin already on the
new version or a newer one is never lowered and keeps its text. A file the
pattern misses aborts the target before anything is written — no half-done bump.

```toml
[[release_watch]]
name    = "some-lib"
repo    = "owner/some-lib"
files   = ["deploy/app.yaml", "deploy/worker.yaml"]   # bumped together, one PR
pattern = 'some-lib:([0-9]+\.[0-9]+\.[0-9]+)'
```

Pins that are *meant* to move independently stay separate `[[release_watch]]`
targets, each with its own `file`, branch and PR — watching one upstream from
two targets is fine and is how two environments are kept on their own release
cadence.

**Container images.** For Kubernetes manifests, name the containers instead of
writing a pattern. deputy then sets each selected container's **whole** `image`
to `<image>:<release>` — registry, repository and tag — rather than splicing a
version into whatever was there:

```toml
[[release_watch]]
name       = "app"
repo       = "owner/app"
image      = "ghcr.io/owner/app"                       # the release image, without a tag
files      = ["deploy/app.yaml", "deploy/worker.yaml"]
containers = ["migrate", "api", "worker"]              # container / initContainer names
```

That matters when a manifest does not always run a release. If a development
pipeline points a container at `registry.example.com/app:sha-abc1234` in the
meantime, a pattern written for the release registry no longer matches; an image
target still finds the container by name. While every selected container runs a
release of `image`, versions are compared as usual. When any runs something else
there is no version to compare, so the PR puts it back on the latest release.
Containers already on that release or a newer one are left as they are.
Set `on_other_image = "skip"` to leave such containers alone until someone moves
them back. Containers you do not list (a `wait-for-db` init helper on `busybox`)
are never touched, and a listed name that matches nothing fails the target before
anything is written.

Auth is the `GH_TOKEN` env var; `GITHUB_REPOSITORY` (`owner/repo`, provided by
Actions) names the repo the PRs are opened on. `--dry-run` needs neither a repo
nor push access.

| Env | Default | Meaning |
|---|---|---|
| `GH_TOKEN` | anonymous | Token for the repo the PRs are opened on (and the upstream lookups). |
| `DEPUTY_API_URL` | `$GITHUB_API_URL`, else `https://api.github.com` | REST base of the forge hosting that repo. |
| `DEPUTY_UPSTREAM_API_URL` | the PR client | REST base to look upstream releases up on, when that is another forge. |
| `DEPUTY_UPSTREAM_TOKEN` | anonymous | Token for `DEPUTY_UPSTREAM_API_URL` (public read is enough). |

A token is dropped when the server redirects to another scheme, host or port, so a
storage host an API links to never receives it. The `run` commands described below
do not get the tokens either, unless `run_env` names them.

#### Groups, follows, gates and commands

Some pins only make sense together: an application, the runtime it was built
against, and the plugins that load into it. Bumped one PR each, every PR is a
combination nobody tested. A **group** bumps several targets (different
upstreams) on one branch, in one commit, as one PR:

```toml
[[release_watch]]
name = "app"
repo = "owner/app"
locations = [                                   # one version, several shapes
  { file = "stack.toml", pattern = '(?m)^app_ref = "v([^"]+)"' },
  { file = "env/pixi.toml", pattern = '(?m)^app = "==([^"]+)"' },
]
available = { conda = { channel = "conda-forge", package = "app" } }

[[release_watch]]
name = "runtime"
repo = "owner/runtime"
locations = [
  { file = "stack.toml", pattern = '(?m)^runtime_image = "[^:]+:([^"]+)"' },
  { file = "env/pixi.toml", pattern = '(?m)^runtime = "==([^"]+)"' },
]
# the version app's own release builds against, read from app at its release tag
follows.target = "app"
follows.file = "deploy/Dockerfile"
follows.pattern = 'RUNTIME_IMAGE=[^:]+:(\S+)'
follows.range = { file = "pixi.toml", pattern = '(?m)^runtime = "([^"]+)"' }
available.conda = { channel = "conda-forge", package = "runtime" }
available.image = "ghcr.io/owner/runtime-base"

[[release_watch]]
name = "plugin"
source = "conda"                                # newest version on the channel
release_url = "https://github.com/owner/plugin/releases/tag/v{version}"
aliases = ["plugin-ui"]
locations = [
  { file = "stack.toml", pattern = '(?m)^plugin = "([^"]+)"' },
  { file = "stack.toml", pattern = 'package = "plugin-ui"\nversion = "([^"]+)"' },
]
available = { conda = { channel = "https://conda.example.com/main", package = ["plugin", "plugin-ui"] } }

[[release_watch_group]]
name = "stack"
targets = ["app", "runtime", "plugin"]
branch = "bump/stack"
pr_title = "fix: {summary}"           # "fix: app 1.4.0, runtime 0.9.2, plugin 2.1.0"
labels = ["release-auto"]
label_on_update = false               # do not re-add a label someone changed
run = [                               # after the rewrite, before the commit
  "pixi lock --manifest-path env/pixi.toml",
  "pixi run check-env",
]
# run_env = ["GH_TOKEN"]              # tokens the commands may see; default: none
```

```sh
deputy release-watch --group stack                    # resolve, rewrite, run, commit, PR
deputy release-watch --all                            # every group + every ungrouped target
```

- **`locations`** gives each file its own pattern, for a version written in
  several shapes. `file`/`files` + `pattern` remains the one-pattern spelling.
  Every match counts: the oldest is the current pin, and all older than the new
  version are rewritten (with `--pin`, all of them).
- **`follows`** derives a target's version from another target's release: the
  file at the leader's release tag, read with the pattern (capture group 1).
  When the leader is not moving, its *current* release is read instead, so the
  follower is caught up if it drifted. An optional **`range`** is read the same
  way and checked (`>=0.9,<0.10`, `0.9.*`, `~=0.9`, `|` = or); a version outside
  it is an error. A follower never downgrades unless forced with `--pin`.
- **`available`** gates a version on it being usable: `conda` (on the channel,
  for every `package` listed; a channel URL or an anaconda.org name such as
  `conda-forge`) and/or `image` (an OCI registry has `<ref>:<tag>`; tag from
  `"{version}"` unless `image = { ref, tag = "v{version}" }`). Both read
  anonymously; `token_env = "VAR"` in either table names an env var holding a
  bearer token. A version that is released but not available yet makes the
  target **waiting**: reported, not an error. In a group it is held at its
  current version while the rest move (`on_waiting = "hold"`, the default), or
  the whole group waits (`on_waiting = "wait"`).
- **`source = "conda"`** takes the newest version (pre-releases only when the
  pin is one) on the `available.conda` channel instead of a GitHub release -- for upstreams whose
  releases the runner cannot read, or where "on the channel" is what released
  means. `repo` is then optional and only used for the release link.
- **`run`** (on a group, or an ungrouped target) runs each command with `sh` in
  the checkout after the rewrite. A non-zero exit aborts the unit, not the ones
  after it: nothing is committed or pushed, deputy's rewrites and the commands'
  changes are put back, and the command's output is in the report. Files the
  commands change (a lock file) are committed with the rewrite. One that git did not
  track before the run stays out of the commit, and the log names it; one with
  uncommitted edits goes in with them, and the log and the PR body name it. Edits
  staged before the run go into the first commit made, and are named there too. Each command sees
  `DEPUTY_VERSION_<TARGET>` (the version the unit leaves each target at; name
  upper-cased, non-alphanumerics as `_`) and `DEPUTY_TMPDIR` (a scratch directory
  outside the checkout).
- **`run_env`** (beside `run`) names the tokens the commands may see. They often
  install and run the new upstream version, which nobody has reviewed yet, so by
  default they get deputy's environment without `GH_TOKEN`, `GITHUB_TOKEN`,
  `DEPUTY_UPSTREAM_TOKEN` and every variable a `token_env` in `deputy.toml` names.
  Every other variable is passed on, other secrets included. When a token that is
  set is withheld, the log names it. To pass one on:

  ```toml
  run     = ["gh release view --repo owner/app"]
  run_env = ["GH_TOKEN"]
  ```

  A command that prints a token passed on this way puts it in the `--json` report
  (and in the `--summary` file when the command fails). deputy masks nothing, and
  GitHub's log masking does not cover a report saved as a file.

Withholding the tokens is no sandbox. The commands run as the same user as deputy:

- They may be able to read deputy's own environment, where the tokens still are.
- `actions/checkout` leaves its token in the checkout's git configuration by
  default (`persist-credentials`), where a command can read it. deputy pushes with
  plain `git push` and relies on those credentials, not on `GH_TOKEN`: with
  `persist-credentials: false`, its push fails unless you set up git access another
  way. A `--no-commit` run does not push.
- A git hook or git setting they leave behind takes effect in deputy's own commit
  and push, which do have the tokens in their environment.

To keep write credentials away from the commands altogether, run them with
`--no-commit` in a job that has none, and `--publish` the result from another job
(see below).

A group is idempotent like a target: one open PR per `branch`, updated in place.
Targets a group names are bumped through the group, not on their own, by `--all`;
`--target <name>` still bumps one alone.

#### Driving it from outside: --json, --pin, --no-commit, --publish

A tool that shows a proposal to a person and only acts on their approval needs
the same answer deputy would act on, and a way to ask for exactly that:

```sh
deputy release-watch --group stack --dry-run --json        # what would move, nothing written
deputy release-watch --group stack --pin app=1.4.0 --only --dry-run --json
deputy release-watch --group stack --no-commit --json > plan.json   # rewrite + run, no commit
deputy release-watch --publish plan.json                   # commit, push, PR exactly that
```

- `--pin NAME=VERSION` (repeatable; a target name or one of its `aliases`)
  forces an exact version. It is still validated: the release or tag must exist
  upstream (or the version must be on the channel, for `source = "conda"`), a
  follower's `range` applies, and the gates apply. `NAME=latest` means "not
  forced". A forced version may be older than the pin.
- `--only` (with `--pin`): targets not named stay where they are, except
  followers, which follow their leader.
- `--no-commit` rewrites and runs the `run` commands but commits nothing: a dry
  run that proves the change (the re-lock solves, the checks pass). The units of
  one run share the checkout, so each file may be changed by one unit only: a unit
  that changes a file an earlier one changed (a pin or a lock file) is an error --
  put the targets in one group, or run the units one at a time. When a run has
  several units, one that errors is undone; a single one is left for looking at.
- `--publish REPORT` commits the files a `--no-commit --json` run listed, pushes
  the branch and opens/updates the PR with the title, body and labels it
  computed. Units that errored are refused, and a unit whose files hold no change
  in the checkout (already published, or not copied over) is an error. This splits the run across two
  machines: resolve and re-lock where the channels are reachable, publish where
  the push credentials are (copy the listed files across with the report).
- `--summary PATH` appends a Markdown table of the report (e.g.
  `$GITHUB_STEP_SUMMARY` in a `run:` step; in the action's `args` it is
  `${{ github.step_summary }}`). `--branch` / `--title` override a single unit's.

Exit status: 1 when any unit errored, else 0 (waiting is not an error).

#### `--json` report (schema `deputy.release-watch/1`)

`--json` prints one JSON document on stdout; logs and command output go to
stderr. Fields are only ever added within a schema version.

```jsonc
{
  "schema": "deputy.release-watch/1",
  "mode": "dry-run",              // dry-run | no-commit | push | publish
  "units": [{
    "kind": "group",              // group | target (an ungrouped target)
    "name": "stack",
    "status": "changed",          // changed | unchanged | waiting | error
    "branch": "bump/stack",
    "base": "main",
    "title": "fix: app 1.4.0, runtime 0.9.2",   // "" unless changed
    "body": "<!-- deputy-release-watch-group:stack -->\n…",  // the PR body
    "labels": ["release-auto"],
    "label_on_update": false,
    "files": ["stack.toml", "env/pixi.toml", "env/pixi.lock"],  // dry-run: rewritten files only
    "commands": [{"cmd": "pixi lock …", "returncode": 0, "output": "…tail"}],
    "pr": null,                   // push/publish: {"number": 12, "url": "…", "action": "opened" | "updated"}
    "error": null,                // why the unit failed (a failing command's output tail included)
    "targets": [{
      "name": "app",
      "repo": "owner/app",        // null for a conda source without repo
      "source": "github",         // github | conda
      "from": "1.3.2",            // the pin now (oldest match)
      "to": "1.4.0",              // the version considered (null if none was found)
      "tag": "v1.4.0",            // upstream tag, when known
      "url": "https://github.com/owner/app/releases/tag/v1.4.0",
      "date": "2026-01-02T03:04:05Z",
      "status": "ok",             // ok (moves) | waiting | not-newer | error
      "forced": false,            // named by --pin
      "follows": null,            // the leader's target name
      "notes": ["…"]              // human-readable reasons: gates, holds, ranges, errors
    }]
  }]
}
```

#### Forgejo / Gitea consumers

The PR side only uses the Gitea-compatible subset of the API, so the consumer
repo can live on Forgejo while the watched upstreams stay on GitHub. Forgejo
Actions sets `GITHUB_API_URL` to the instance's `/api/v1`, so only the upstream
needs naming:

```yaml
- run: deputy release-watch --all
  env:
    GH_TOKEN: ${{ secrets.BOT_TOKEN }}   # a bot account's token, so its PRs notify you
    GITHUB_REPOSITORY: ${{ github.repository }}
    DEPUTY_UPSTREAM_API_URL: https://api.github.com
    DEPUTY_UPSTREAM_TOKEN: ${{ secrets.GITHUB_READ_TOKEN }}
```

Two Forgejo differences worth knowing: it ignores the `head` filter when listing
PRs (deputy matches the head branch itself), and adding a label the repo does
not have is not an auto-create as on GitHub — create the `labels` up front, or
set `labels = []`.

#### Scheduled workflow (consumer side)

A repo wires it up with a cron workflow that checks out and runs `release-watch`
through the action. Generic example:

```yaml
# .github/workflows/release-watch.yml
name: release-watch
on:
  schedule:
    - cron: "0 6 * * 1"      # every Monday 06:00 UTC
  workflow_dispatch: {}        # allow manual runs

permissions:
  contents: write             # push the bump branch
  pull-requests: write        # open/update the PR

jobs:
  watch:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: Krande/deputy@v0.13.1
        with:
          command: release-watch
          args: --all
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

## deputy.toml

Keep the static flags in a `deputy.toml` so workflows pass only what changes per
run. Precedence is **CLI flag / env var → `deputy.toml` → built-in default**, so
flags always win. Found at `./deputy.toml` (override with `--config` /
`$DEPUTY_TOML`); everything works with no file at all, on defaults. A path given by
`--config` or a non-empty `DEPUTY_TOML` has to exist: otherwise every command that
reads the file stops with an error naming it (exit 2) instead of running on defaults.

A top-level table or key deputy does not know (`[relase]`) does nothing. It gets a
warning on stderr, an annotation in Actions, that names it and the closest known one.

```toml
[images]                                    # optional: name -> ref, keeps targets DRY
app = "registry.example.com/web-app"

[[gitops]]                                  # repeatable rollout targets
name       = "web-app-beta"
image      = "app"  # an [images] key, or a full ref inline
repo_dir   = "gitops"
file       = "clusters/prod/web-app.yaml"
kind       = "Deployment"
image_path = "spec.template.spec.containers.0.image"
message    = "chore({name}): deploy {tag}"  # {name}/{tag}/{image}/{kind} templated

[[release_watch]]                           # repeatable dependency-watch targets
name          = "some-lib"                  # label used in branch/commit/PR text
repo          = "owner/some-lib"            # upstream repo to query for the latest release
file          = "requirements.txt"          # file in THIS repo holding the pin
                                            # (or files = [...] to bump several in one PR)
pattern       = 'some-lib==([0-9]+\.[0-9]+\.[0-9]+)'  # regex; group 1 = the version to bump
# optional, with sensible defaults:
pr_title      = "chore: bump {name} to {version}"     # {name}/{version} templated
branch_prefix = "deputy/release-watch"      # head branch is "<branch_prefix>/<name>"
labels        = ["dependencies"]            # labels applied to the PR

[pr_review]
marker        = "<!-- MY_PR_BOT -->"        # keep an existing sticky-comment thread
default_label = "release-skip"              # label applied when a PR carries no release-*
                                            # (default: "release-auto")

[release]                                   # semantic-release overrides (see below)
version_toml = ["pyproject.toml:project.version"]
version_json = ["src/frontend/package-lock.json"]  # npm-aware bump; deputy's own key
```

### `[pr_review]` schema

| Field | Required | Default | Meaning |
|---|---|---|---|
| `marker` | no | `<!-- DEPUTY_PR_BOT -->` | Sticky-comment marker; set it to a previous bot's marker to keep an existing thread. |
| `default_label` | no | `release-auto` | The `release-*` label `pr-review` applies when a PR carries none. The built-in default releases at whatever the commit history implies; set it to `release-skip` to make releasing opt-in instead. One of `release-skip` / `release-auto` / `release-patch` / `release-minor` / `release-major` — anything else is a hard error rather than a silent fallback. |

`default_label` is honoured by **both** flows: `pr-review` applies it to the PR,
and `tag-on-merge` falls back to it when the PR carries no `release-*` label (so
a PR that never went through `pr-review`, or had its label removed, still gets
the repo's intended behaviour). An explicit label always wins over the default —
in particular a PR labelled `release-skip` never releases, whatever the default is.

#### Other labels starting with `release-`

deputy knows exactly five: `release-skip`, `release-auto`, `release-patch`,
`release-minor` and `release-major`. Any other label decides nothing, and deputy
never removes it. What `pr-review` does with one that starts with `release-` depends
on how close it is to the five:

* **A near miss** is taken for a mistyped label: one letter added, missing or
  replaced, two neighbouring letters swapped, or other upper and lower case after
  `release-` (`release-skipp`, `release-pacth`, `release-Minor`). The label check
  fails, also beside a valid label, and the comment names the label it is probably
  meant to be. The PR does not get the default label, so fix it on the PR.
* **Any other**, such as `release-notes`, only gets a warning in the comment. The PR
  is checked, and gets the default label, as if that label were not there. This
  includes `release-ship`, `release-auth`, `release-batch` and `release-watch`,
  though they are one letter away from a known label.

`tag-on-merge` ignores both kinds: it releases by the valid label, or by the default
when there is none. For a near miss it adds a `::warning::` naming it.

#### The default yields to an explicit label

The default is a **stand-in**, so deputy takes it back off the PR as soon as a
real choice appears next to it. Add `release-patch` to a PR deputy has already
defaulted to `release-auto`, and the next `pr-review` run removes `release-auto`
and says so in its comment; the PR is left carrying exactly one label.

This matters because **two `release-*` labels release nothing at all**. Without
the rule, the most ordinary sequences leave two behind and the PR merges green
with no version cut and nothing to notice:

* deputy defaults a label-less PR, then the author adds the label they wanted;
* someone removes a label and re-adds it to re-trigger the check — the removal
  re-runs `pr-review` against a PR with no `release-*` label, so the default goes
  on, and re-adding the real label makes two.

`tag-on-merge` applies the same rule, so a PR that merged still carrying both
releases at the explicit label's level rather than silently doing nothing.

Deliberately **not** covered: two *explicit* labels (`release-patch` +
`release-minor`) remain a hard error. Guessing between two stated choices would
ship the wrong version, and the only label deputy will ever remove from a PR is
the default it applies itself. One consequence worth knowing: a label set carries
no author, so a PR labelled with the default *by hand* looks identical to one
deputy defaulted, and the rule drops it too.

Your `pr-review` workflow should therefore trigger on `labeled` as well as
`unlabeled`:

```yaml
on:
  pull_request:
    types: [opened, synchronize, edited, labeled, unlabeled, reopened]
```

Without `labeled`, adding a release label never re-runs the review, so the green
tick you merge on was calculated against a label set that no longer exists.
deputy's own label edits do not re-trigger the workflow (events raised with
`GITHUB_TOKEN` do not start workflow runs), and a repeated run is a no-op anyway.

Note the key lives under `[pr_review]`, **not** `[release]`: `[release]` is
deep-merged into the semantic-release config deputy generates, so a deputy-only
key there would be handed to semantic-release.

### `[[release_watch]]` schema

| Field | Required | Default | Meaning |
|---|---|---|---|
| `name` | yes | — | Identifier for the target; used in the branch, commit, PR title, and marker. |
| `repo` | yes | — | Upstream repo (`owner/name`) queried for the latest release/tag. |
| `file` / `files` | yes (one of) | — | Path(s) in **this** repo holding the pin; `files` bumps several in one PR. |
| `pattern` | pattern targets | — | Regex locating the pin; **capture group 1** is the version substring rewritten in place (no group → the whole match is replaced). |
| `image` | image targets | — | Release image without a tag (`ghcr.io/owner/app`); selected containers are set to `<image>:<tag>`. Mutually exclusive with `pattern`. |
| `containers` | image targets | — | Names of the containers / initContainers to set, searched in every YAML document of every file. |
| `tag_template` | no | `{version}` | Image tag written for a release; e.g. `v{version}` when the images keep the `v`. |
| `on_other_image` | no | `replace` | What to do with a selected container that runs something other than a release of `image`: `replace` it with the latest release, or `skip` the target. |
| `pr_title` | no | `chore: bump {name} to {version}` | PR title; `{name}` / `{version}` templated. |
| `branch_prefix` | no | `deputy/release-watch` | Head branch is `<branch_prefix>/<name>`. |
| `labels` | no | `["dependencies"]` | Labels applied to the opened/updated PR. |
| `locations` | no | — | `[{file, pattern}, …]`: per-file patterns, instead of `file`/`files` + `pattern`. |
| `follows` | no | — | `{target, file, pattern, range = {file, pattern}}`: derive the version from another target's release (see above). |
| `available` | no | — | `{conda = {channel, package (str or list), subdirs, token_env}, image = "<ref>" or {ref, tag, token_env}}`; `conda` may be a list of tables. |
| `source` | no | `github` | `github` (latest Release, else semver tag of `repo`) or `conda` (newest version on `available.conda`). |
| `release_url` | no | the release's page (image targets: no link) | Link template (`{version}`) for the report and PR body. |
| `aliases` | no | `[]` | Other names `--pin` accepts for this target. |
| `display_name` | no | `name` | How the target reads in a group's `{summary}`. |
| `run` | no | `[]` | Commands run after the rewrite, before the commit (ungrouped target). |
| `run_env` | no | `[]` | API token variables the `run` commands get after all, e.g. `["GH_TOKEN"]` (ungrouped target). |
| `pr_body` | no | `""` | Text appended to the PR body. |
| `label_on_update` | no | `true` | Re-apply `labels` when updating an open PR (they are always applied on open). |

A target using `follows`, `available`, `run`, `run_env`, `locations`, `source`, `aliases`,
`release_url`, `pr_body` or `label_on_update` is bumped through the plan/apply
engine: the PR body is then a table, and the commit message is the PR title. One
using none of them keeps the original flow, unchanged. Image targets take
`release_url`, `pr_body` and `label_on_update` in their own flow. They
bump alone: they cannot be in a group or in a `--json` / `--pin` / `--no-commit` run.

### `[[release_watch_group]]` schema

| Field | Required | Default | Meaning |
|---|---|---|---|
| `name` | yes | — | Identifier; used in the default branch and the PR marker. |
| `targets` | yes | — | `[[release_watch]]` names bumped together. |
| `branch` | no | `deputy/release-watch/<name>` | Head branch of the group's PR. |
| `pr_title` | no | `chore: bump {summary}` | `{summary}` = `"<display_name> <version>, …"` of the targets that move; `{name}`. |
| `labels` | no | `["dependencies"]` | Labels for the PR. |
| `label_on_update` | no | `true` | Re-apply `labels` when updating the open PR. |
| `run` | no | `[]` | Commands run after the rewrite, before the commit; any failure aborts the group. |
| `run_env` | no | `[]` | API token variables the `run` commands get after all, e.g. `["GH_TOKEN"]`. |
| `on_waiting` | no | `hold` | `hold`: a waiting target stays, the rest move. `wait`: nothing moves while any target waits. |
| `pr_body` | no | `""` | Text appended to the PR body. |

The upstream tag is normalised (a leading `v` is stripped) before it is spliced
into the captured span, so a `v1.2.3` release lands as `1.2.3`. Put any literal
`v` or quotes **outside** the capture group in your `pattern`.

## Release config is self-contained

deputy ships the semantic-release defaults itself (`tag_format = "v{version}"`,
conventional parser, main branch, push over `origin`, upload to the VCS release), so a
repo needs **no** `action_config.toml` / `[tool.semantic_release]` block. At
release time deputy renders a config from *its defaults ⊕ your `[release]`
overrides* and hands that to semantic-release. Override any key under `[release]`
(e.g. `version_toml`, `tag_format`, `commit_parser_options`).

deputy pins python-semantic-release 10.7.0. Its defaults moved on from 8.5.1,
which deputy pinned up to v0.10.0, and deputy sets the changed ones back so
an upgrade does not change how a repo releases: `allow_zero_version = true`
(otherwise a 0.x project's next release is 1.0.0), `parse_squash_commits` and
`ignore_merge_commits` off, `changelog.mode = "init"` (regenerate from history)
and `mask_initial_release = false`. What does change is the stock changelog and
release-notes template: semantic-release 10 renders one line per commit (the
subject) under headings like "Features" and "Bug fixes", where 8.5.1 rendered
whole commit messages. A custom template under `changelog.template_dir` keeps
working, with one catch: the parser now moves a squash merge's trailing `(#N)`
from the subject into `commit.linked_merge_request`.

### Where the version gets written

| Key | Mechanism | Use it for |
|---|---|---|
| `version_toml` | TOML-aware, one exact key | `pyproject.toml:project.version` |
| `version_variables` | regex, replaces **every** match in the file | `src/deputy/__init__.py:__version__` |
| `version_json` | JSON-aware, the package's own version only | `package.json`, `package-lock.json` |

The first two are semantic-release's own. `version_json` is deputy's, and exists
because the regex one cannot safely touch an npm lockfile:

```toml
[release]
version_toml = ["pyproject.toml:project.version"]
version_json = ["src/frontend/package.json", "src/frontend/package-lock.json"]
```

A `version_variables` entry is `file:variable`, optionally with a third part:
`:nf` (the default) stamps the bare number, `:tf` stamps it in `tag_format`.
`:tf` is what keeps a pinned install command current, e.g. a README line
`pixi global install x --git <url> --tag v1.2.3` with:

```toml
[release]
version_variables = ["README.md:--tag:tf"]
```

The variable is matched literally (not as a regex); the separator after it can
be `=`, `:`, `==`, `:=`, `@` or a space; quotes around the value are optional.

It substitutes **every** match. In a `package-lock.json` every dependency carries a
`"version"` key — on one real 230-dependency lock the pattern matches **471
times** — so pointing it at a lockfile rewrites the whole dependency tree to the
project version. `version_json` parses the file instead and writes only the
package's *own* version:

* the root-level `"version"` (`package.json`, and lockfileVersion 1, 2 and 3); and
* `packages[""]["version"]` — npm's empty-string key for the root package
  (lockfileVersion 2 and 3; a v1 lock has no `packages` table, so only the root
  field is written).

Nothing under `dependencies`, and no non-empty key under `packages`, is touched.

Notes:

* **Paths only, no `file:field` suffix.** Which fields to write is implied by the
  format — and a lockfile carries the version in two places at once, which no
  single pointer could express anyway.
* **Formatting is preserved byte for byte.** The indent, newline style (LF/CRLF)
  and trailing newline are detected and reproduced, so a bump is a two-line diff
  rather than a whole-file reformat that `npm install` would undo. deputy verifies
  this by re-rendering the *unmodified* document first, and refuses to write if it
  does not come back identical.
* **It fails loudly.** A missing file, invalid JSON, a missing or non-semver root
  `version`, or a file that cannot be reproduced aborts the release with an error
  naming the file. Silence is how a lockfile drifts several minor versions behind.
* **It lands in the version commit.** deputy writes and `git add`s these files
  just before running semantic-release, which commits whatever is in the index —
  so they are part of the commit that gets tagged, not a dirty tree left behind.
  If `git add` refuses a file (one `.gitignore` covers, say), the release stops
  there, naming the files, before anything is committed or tagged. The same goes for
  a package's changelog.
  When semantic-release reports that no release is due, the files are left alone.
* `version_json` is stripped from the config handed to semantic-release, which
  knows nothing about it.

Note `version_variables` still works for `package.json` on its own — its own
`"version"` happens to be the only match — but the quoted form is required
(`'src/frontend/package.json:"version"'`): the bare token `version` matches TOML's
`version = "…"` and never JSON, where the key carries a closing quote before the
colon.

### Several packages in one repo

A repo that ships more than one thing — an app and its plugins, a library and a
tool built on it — can give each its own version, tag, changelog and GitHub
Release, so a change to one does not bump the others. Declare them as
`[[release.packages]]`:

```toml
[release]
# shared semantic-release keys apply to every package
commit_parser_options = { minor_tags = ["feat"], patch_tags = ["fix", "perf"] }

[[release.packages]]
name = "app"
path = "app"                                       # files under here belong to it
version_toml = ["app/pyproject.toml:project.version"]

[[release.packages]]
name = "plugin"
path = "plugins/plugin"
version_toml = ["plugins/plugin/pyproject.toml:project.version"]
# optional: tag_format (default "<name>-v{version}"), changelog_file (default
# "<path>/CHANGELOG.md"), commit_message, build_command, assets,
# version_variables, version_json
```

`path` is a directory inside the repository, relative to its root; `./app` and `app/`
are read as `app`. The root itself (`.`) or a path outside the repository is an error.

On a merged PR, deputy releases the packages whose `path` the PR touched, one
semantic-release run each: the package's own version files, commit (`<name>
<version>`), tag (`app-v1.3.0`) and Release. Packages the PR did not touch keep
their version. `pr-review` lists the next version per touched package in its comment.

What the PR touched is its file list on GitHub, the same one the comment uses,
together with the merge commit's diff (`git diff --no-renames <merge>^1 <merge>`).
So every commit of a rebase merge counts, and a file moved from one package to
another counts for both. If either list cannot be read, the job fails rather than
skip a package.

Two things differ from a single-package repo, both because semantic-release
has no notion of paths — reading the commits since a package's last tag would
also count every other package's commits in that range:

* **Under `release-auto` the bump comes from the PR title**: `fix:`/`perf:` patch,
  `feat:` minor, `!` or `BREAKING CHANGE` major (per `commit_parser_options`);
  other types release nothing. With `major_on_zero = false`, a breaking title is a
  minor while the package's last released version is 0.x (or it has none yet), as
  semantic-release does by itself. An explicit `release-patch`/`-minor`/`-major`
  label applies to every touched package as it is, so `release-major` still takes
  0.x to 1.0.0; `release-skip` releases none.
* **deputy writes the changelog entry and the Release**: one entry per release
  (the PR title and link) in the package's changelog, staged so it lands in the
  version commit, and a GitHub Release for the tag with the same text.
  semantic-release runs with `--no-changelog --no-vcs-release`.

Version locations are not inherited from `[release]` (a root `pyproject.toml` is
not every package's version file), so each package names its own. A package
with no tag of its own yet starts from semantic-release's default; to continue an
existing version, tag the current commit (`git tag app-v1.2.0`) before the first
release. Several touched packages are released one after another, and the first
failure stops the rest; re-running the job releases those that are still missing.
Without `[[release.packages]]` nothing changes.

## Releasing

deputy dogfoods its own CI: `pr-review.yaml` and `tag-on-pr-merge.yaml` run the
action from this repository (`uses: ./`) against deputy's own PRs and merges, so
releasing deputy never depends on a previous deputy release. To cut a release, merge a PR
carrying exactly one `release-*` label (`release-patch` / `release-minor` /
`release-major`); `tag-on-merge` then bumps the version (`pyproject.toml`,
`src/deputy/__init__.py` and the examples in this README), tags `vX.Y.Z`, and
publishes a GitHub Release. A `release-skip` PR merges without cutting a tag.

A PR with no `release-*` label gets the repo's default — `release-auto` unless
`[pr_review].default_label` says otherwise. deputy's own `deputy.toml` keeps the
built-in, so forgetting the label releases at the level the commit history
implies rather than silently releasing nothing. Add the label you actually want
and deputy removes the default it applied, so the PR never ends up with the two
labels that would quietly suppress the release.

## Why

Logic in YAML can't be run, tested, or debugged locally. The bug deputy was born
from — an empty PR comment caused by semantic-release's newline-less `tag=` line
corrupting the next step's `GITHUB_OUTPUT` — needed a live PR and log forensics
to find. Here it's a one-line unit test
(`test_version.py::test_isolated_env_strips_the_actions_output_handshake`).

## Design

Pure decision logic with no I/O, plus thin injectable adapters:

```
labels.py        release-* label -> bump decision              (pure)
pr_checks.py     conventional-title + one-label checks         (pure)
comment.py       render the sticky markdown body               (pure)
gitops.py        patch a container image in YAML text          (pure)
release_watch.py semver compare + pinned-version rewrite       (pure)
jsonversion.py   npm-aware version rewrite, formatting-preserving (pure)
config.py        deputy.toml loader, precedence, release defaults (pure)
version.py       semantic-release wrappers (env-isolated, injectable runner)
actions_io.py    read the event payload; write GITHUB_OUTPUT   (heredoc-safe)
github.py        GitHubClient protocol + REST impl (comments, labels, releases, PRs)
gitutils.py      git helpers (injectable runner)
flows.py         pr_review()/tag_on_merge()/gitops_update()/release_watch() — every side effect is a parameter
cli.py           wire the real adapters from env/args/deputy.toml; argparse entrypoints
```

`flows.py` takes the GitHub client, file reader/writer, version calculator, and
git helpers as arguments, so every flow runs under pytest with in-memory fakes
(`tests/fakes.py`) — no GitHub, no git, no semantic-release, no Actions runner.

## Environment overrides

Prefer `deputy.toml`; these env vars exist for workflows and back-compat and take
precedence over it:

| Env | Purpose |
|---|---|
| `DEPUTY_TOML` | Path to `deputy.toml` (default `./deputy.toml`). Empty counts as unset; a path that is no file is an error. |
| `DEPUTY_MARKER` | Sticky-comment marker; overrides `[pr_review].marker`. Set to a previous bot's marker to keep an existing thread. |
| `DEPUTY_DEFAULT_LABEL` | Default `release-*` label for a PR carrying none; overrides `[pr_review].default_label`. Empty counts as unset. |
| `DEPUTY_CONFIG` | Use an existing semantic-release config file **as-is** instead of rendering one from `[release]` (back-compat). |

## Develop & test

```sh
python -m venv .venv && . .venv/Scripts/activate   # or bin/activate on POSIX
pip install -c constraints.txt -e . pytest ruff
pytest -q
ruff format --check src tests && ruff check src tests
```

Tests need nothing installed beyond the dev deps — `tests/conftest.py` puts
`src/` on the path.

## Extending

Add a command: a pure function or two for the decision, an adapter method if it
needs a new side effect, a `flows.py` function that takes those as parameters, a
`cli.py` subcommand that wires the real ones, and tests using the fakes. Keep
side effects out of the pure modules.
