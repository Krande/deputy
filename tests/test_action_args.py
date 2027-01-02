"""The composite action's last step, run as the runner would run it.

The step's own `run:` text is taken from action.yml and started with a fake
`deputy` first on PATH, which records its arguments.
"""

import json
import os
import pathlib
import re
import shlex
import subprocess
import sys

import pytest
from ruamel.yaml import YAML

ACTION = YAML(typ="safe").load(pathlib.Path(__file__).resolve().parent.parent / "action.yml")
STEPS = ACTION["runs"]["steps"]

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake deputy is a POSIX script")

FAKE_DEPUTY = """\
#!{python} -IS
import json, os, pathlib, signal, sys
here = pathlib.Path(__file__).parent
(here / "argv.json").write_text(json.dumps(sys.argv[1:]))
(here / "env.json").write_text(json.dumps(dict(os.environ)))
print("deputy ran", flush=True)
{body}
"""

FORWARDED_INPUTS = [
    ("github-token", "GITHUB_TOKEN", "input-tok", "job-tok"),
    ("github-token", "GH_TOKEN", "input-tok", "job-tok"),
    ("has-source-key", "HAS_SOURCE_KEY", "false", "true"),
    ("config", "DEPUTY_TOML", "in.toml", "job.toml"),
    ("marker", "DEPUTY_MARKER", "in-marker", "job-marker"),
    ("default-label", "DEPUTY_DEFAULT_LABEL", "release-minor", "release-patch"),
]


def _eval_term(term: str, inputs: dict[str, str], job_env: dict[str, str]) -> str:
    if m := re.fullmatch(r"inputs\.([\w-]+)", term):
        return inputs[m[1]]
    if m := re.fullmatch(r"env\.([\w]+)", term):
        return job_env.get(m[1], "")
    raise AssertionError(f"unexpected action expression term: {term!r}")


def _eval_expr(value: str, inputs: dict[str, str], job_env: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        for part in match[1].split("||"):
            result = _eval_term(part.strip(), inputs, job_env)
            if result:
                return result
        return ""

    return re.sub(r"\$\{\{(.*?)\}\}", replace, value)


@pytest.fixture
def run_step(tmp_path):
    def run(args="", command="release-watch", body="", with_inputs=None, job_env=None):
        fake = tmp_path / "deputy"
        fake.write_text(FAKE_DEPUTY.format(python=sys.executable, body=body), encoding="utf-8")
        fake.chmod(0o755)
        step = STEPS[-1]
        script = tmp_path / "script.py"
        script.write_text(step["run"], encoding="utf-8")
        interpreter, *options = shlex.split(step["shell"])
        assert interpreter == "python"

        inputs = {name: spec.get("default", "") for name, spec in ACTION["inputs"].items()}
        inputs |= {"command": command, "args": args}
        if with_inputs:
            inputs |= with_inputs
        ambient = dict(job_env or {})
        step_env = {key: _eval_expr(value, inputs, ambient) for key, value in step["env"].items()}
        base_env = {k: v for k, v in os.environ.items() if k not in step["env"]}
        done = subprocess.run(
            [sys.executable, *(o.replace("{0}", str(script)) for o in options)],
            cwd=tmp_path,
            env=base_env
            | ambient
            | step_env
            | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        record = tmp_path / "argv.json"
        argv = json.loads(record.read_text(encoding="utf-8")) if record.exists() else None
        return argv, done

    return run


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("", []),
        ("--all --dry-run", ["--all", "--dry-run"]),
        ("""--title "two words" --branch 'x y'""", ["--title", "two words", "--branch", "x y"]),
        ("--title ''", ["--title", ""]),
        ("--all\n--dry-run\n", ["--all", "--dry-run"]),
        ("--all \\\n  --dry-run", ["--all", "--dry-run"]),
        ("--al\\\nl", ["--all"]),
        ('"one \\\ntwo"', ["one two"]),
        ("'one \\\ntwo'", ["one \\\ntwo"]),
        ("one\\\\\ntwo", ["one\\", "two"]),
        (r'a\ b "say \"hi\"" "c:\d"', ["a b", 'say "hi"', r"c:\d"]),
        (r'"\$5 \`x\`" \$6', ["$5 `x`", "$6"]),
        (r"'\$5'", [r"\$5"]),
        ("* ~ # a", ["*", "~", "#", "a"]),
    ],
)
def test_args_are_split_into_words(run_step, args, expected):
    argv, done = run_step(args)
    assert argv == ["release-watch", *expected]
    assert done.returncode == 0


@pytest.mark.parametrize(
    ("command", "expected"),
    [("--help", ["--help"]), ("gitops-update --all", ["gitops-update", "--all"])],
)
def test_command_is_split_the_same_way(run_step, command, expected):
    argv, done = run_step(command=command)
    assert argv == expected
    assert "::" not in done.stdout + done.stderr


@pytest.mark.parametrize(
    "args",
    [
        "$(touch marker)",
        "`touch marker`",
        "; touch marker",
        "| touch marker",
        "&& touch marker",
        "> marker",
        "a\ntouch marker",
        "$HOME $GITHUB_TOKEN",
        "--summary $GITHUB_STEP_SUMMARY",
    ],
)
def test_shell_syntax_is_passed_as_text(run_step, tmp_path, args):
    argv, _ = run_step(args)
    assert argv == ["release-watch", *args.split()]
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("args", ["--title $zebra$zebra", "--title `zebra`"])
def test_one_warning_without_the_value_before_deputys_output(run_step, args):
    _, done = run_step(args)
    warning, deputy = done.stdout.splitlines()
    assert warning.startswith("::warning::")
    assert "${{ }}" in warning
    assert deputy == "deputy ran"
    assert "zebra" not in done.stdout + done.stderr


@pytest.mark.parametrize("args", ['--title "zebra', "--title 'zebra", "zebra\\"])
def test_args_that_cannot_be_split_are_an_error(run_step, args):
    argv, done = run_step(args)
    assert argv is None
    assert done.returncode == 1
    (line,) = (done.stdout + done.stderr).splitlines()
    assert line.startswith("::error::")
    assert "'args'" in line
    assert "zebra" not in line


@pytest.mark.parametrize(
    ("body", "code"),
    [("sys.exit(3)", 3), ("os.kill(os.getpid(), signal.SIGTERM)", 128 + 15)],
)
def test_exit_code_is_passed_on(run_step, body, code):
    _, done = run_step(body=body)
    assert done.returncode == code


def test_an_interrupt_of_the_step_lets_deputy_finish(run_step):
    # The runner sends SIGINT to the step's own process when a job is cancelled.
    _, done = run_step(body="os.kill(os.getppid(), signal.SIGINT); sys.exit(3)")
    assert done.returncode == 3
    assert done.stderr == ""


def test_no_run_text_contains_an_expression():
    scripts = [step["run"] for step in STEPS if "run" in step]
    assert scripts
    assert not [script for script in scripts if "${{" in script]


def _recorded_env(tmp_path: pathlib.Path) -> dict[str, str]:
    return json.loads((tmp_path / "env.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("input_name", "env_name", "input_val", "job_val"), FORWARDED_INPUTS)
def test_input_wins_over_job_env(run_step, tmp_path, input_name, env_name, input_val, job_val):
    _, done = run_step(with_inputs={input_name: input_val}, job_env={env_name: job_val})
    assert done.returncode == 0
    assert _recorded_env(tmp_path)[env_name] == input_val


@pytest.mark.parametrize(("input_name", "env_name", "input_val", "job_val"), FORWARDED_INPUTS)
def test_omitted_input_keeps_job_env(run_step, tmp_path, input_name, env_name, input_val, job_val):
    _, done = run_step(job_env={env_name: job_val})
    assert done.returncode == 0
    assert _recorded_env(tmp_path)[env_name] == job_val


@pytest.mark.parametrize(("input_name", "env_name", "input_val", "job_val"), FORWARDED_INPUTS)
def test_neither_input_nor_job_env_is_empty(
    run_step, tmp_path, input_name, env_name, input_val, job_val
):
    _, done = run_step()
    assert done.returncode == 0
    assert _recorded_env(tmp_path)[env_name] == ""


@pytest.mark.parametrize(
    ("with_inputs", "job_env", "expected_github", "expected_gh"),
    [
        ({}, {"GITHUB_TOKEN": "job-github"}, "job-github", ""),
        ({}, {"GH_TOKEN": "job-gh"}, "", "job-gh"),
        ({}, {"GITHUB_TOKEN": "job-github", "GH_TOKEN": "job-gh"}, "job-github", "job-gh"),
        (
            {"github-token": "in-tok"},
            {"GITHUB_TOKEN": "job-github", "GH_TOKEN": "job-gh"},
            "in-tok",
            "in-tok",
        ),
    ],
)
def test_github_and_gh_tokens_fall_back_independently(
    run_step, tmp_path, with_inputs, job_env, expected_github, expected_gh
):
    _, done = run_step(with_inputs=with_inputs, job_env=job_env)
    assert done.returncode == 0
    env = _recorded_env(tmp_path)
    assert env["GITHUB_TOKEN"] == expected_github
    assert env["GH_TOKEN"] == expected_gh


def test_github_token_has_no_implicit_default():
    assert ACTION["inputs"]["github-token"].get("default", "") == ""
    step_env = STEPS[-1]["env"]
    assert "github.token" not in step_env["GITHUB_TOKEN"]
    assert "github.token" not in step_env["GH_TOKEN"]
