"""scripts/check_selfhosted.py (D-044): which workflows may reach the self-hosted runner."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_selfhosted", Path(__file__).resolve().parents[1] / "check_selfhosted.py"
)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

REPO_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

GOOD_JOB = """
jobs:
  run:
    runs-on: [self-hosted, gyazo-runner]
    if: github.ref == 'refs/heads/main'
    environment: runner
    steps: [{run: hostname}]
"""


def write(tmp_path, text, name="wf.yml"):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def problems(tmp_path, text):
    return cs.check(write(tmp_path, text) / "wf.yml")


def test_repo_workflows_pass():
    assert cs.main(["x", str(REPO_WORKFLOWS)]) == 0


@pytest.mark.parametrize(
    "on",
    [
        "on: workflow_dispatch",
        "on: [workflow_dispatch, schedule]",
        "on:\n  push:\n    branches: [main]\n  workflow_dispatch:",
    ],
)
def test_allowed_triggers(tmp_path, on):
    assert problems(tmp_path, on + GOOD_JOB) == []


@pytest.mark.parametrize(
    "on",
    [
        "on: pull_request",
        "on: [pull_request_target]",
        "on:\n  workflow_run:\n    workflows: [x]",
        "on:\n  workflow_call:",
        "on: push",  # every branch
        "on:\n  push:\n    branches: [main, dev]",
        "on:\n  push:\n    branches: ['**']",
        "on:\n  push:\n    branches: [main]\n    tags: ['v*']",
        "on:\n  push:\n    branches-ignore: [dev]",
        "on:\n  issue_comment:",
    ],
)
def test_unsafe_triggers_fail(tmp_path, on):
    assert problems(tmp_path, on + GOOD_JOB)


@pytest.mark.parametrize(
    "runs_on",
    ["self-hosted", "gyazo-runner", "[self-hosted, linux]", "${{ inputs.runner }}", "{group: x}"],
)
def test_runner_jobs_detected(tmp_path, runs_on):
    text = f"on: pull_request\njobs:\n  j:\n    runs-on: {runs_on}\n    steps: [{{run: x}}]\n"
    assert problems(tmp_path, text)


def test_hosted_jobs_ignored(tmp_path):
    text = "on: pull_request\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps: [{run: x}]\n"
    assert problems(tmp_path, text) == []


def test_missing_guard_and_environment(tmp_path):
    text = "on: workflow_dispatch\njobs:\n  j:\n    runs-on: self-hosted\n    steps: [{run: x}]\n"
    found = problems(tmp_path, text)
    assert any("guard" in f for f in found)
    assert any("environment" in f for f in found)


def test_environment_as_mapping(tmp_path):
    text = "on: workflow_dispatch" + GOOD_JOB.replace(
        "environment: runner", "environment: {name: runner}"
    )
    assert problems(tmp_path, text) == []


def test_main_exit_codes(tmp_path):
    write(tmp_path, "on: pull_request\njobs:\n  j:\n    runs-on: self-hosted\n")
    assert cs.main(["x", str(tmp_path)]) == 1
    assert cs.main(["x", str(tmp_path / "empty")]) == 1


@pytest.mark.parametrize(
    "runs_on", ["Self-Hosted", "[Linux, X64]", "my-box", "[ubuntu-latest, self-hosted]"]
)
def test_any_non_hosted_label_counts(tmp_path, runs_on):
    text = f"on: pull_request\njobs:\n  j:\n    runs-on: {runs_on}\n    steps: [{{run: x}}]\n"
    assert problems(tmp_path, text)


@pytest.mark.parametrize("runs_on", ["Ubuntu-24.04", "windows-latest", "[macos-15]"])
def test_hosted_labels_any_case(tmp_path, runs_on):
    text = f"on: pull_request\njobs:\n  j:\n    runs-on: {runs_on}\n    steps: [{{run: x}}]\n"
    assert problems(tmp_path, text) == []


@pytest.mark.parametrize(
    "guard",
    [
        "github.ref == 'refs/heads/main' || true",
        "github.ref == 'refs/heads/main-evil'",
        "\"!(github.ref == 'refs/heads/main')\"",  # quoted: a bare ! is a YAML tag
        "github.event_name == 'push'",
        "\"${{ github.ref == 'refs/heads/main' || always() }}\"",
    ],
)
def test_weak_guards_fail(tmp_path, guard):
    text = "on: workflow_dispatch" + GOOD_JOB.replace(
        "if: github.ref == 'refs/heads/main'", f"if: {guard}"
    )
    assert any("guard" in f for f in problems(tmp_path, text))


@pytest.mark.parametrize(
    "guard",
    [
        "\"${{ github.ref == 'refs/heads/main' }}\"",
        "github.ref=='refs/heads/main' && github.event_name != 'push'",
    ],
)
def test_strong_guards_pass(tmp_path, guard):
    text = "on: workflow_dispatch" + GOOD_JOB.replace(
        "if: github.ref == 'refs/heads/main'", f"if: {guard}"
    )
    assert problems(tmp_path, text) == []
