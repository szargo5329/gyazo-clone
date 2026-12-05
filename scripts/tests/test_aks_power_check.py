import importlib.util
import io
import json
import pathlib
import subprocess

import pytest

_PATH = pathlib.Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "aks_power_check.py"
_spec = importlib.util.spec_from_file_location("aks_power_check", _PATH)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


@pytest.mark.parametrize(
    "command",
    [
        "terraform apply tfplan",
        "terraform -chdir=infra/terraform/envs/dev apply -auto-approve",
        'terraform plan "-state=x" && terraform apply bootstrap.tfplan',
        "gh workflow run apply.yml --ref main",
        "gh workflow run apply.yaml",
    ],
)
def test_apply_commands_match(command):
    assert hook.is_apply(command)


@pytest.mark.parametrize(
    "command",
    [
        "terraform plan -out=tfplan",
        "terraform -chdir=infra/terraform/envs/dev validate",
        "kubectl apply -k deploy/manifests",
        "gh workflow run build.yml",
        "git log --grep apply",
        "terraform fmt | grep apply",
        "terraform plan -out=apply.tfplan",
    ],
)
def test_other_commands_do_not_match(command):
    assert not hook.is_apply(command)


def test_asks_when_stopped():
    out = hook.decide("terraform apply tfplan", state_fn=lambda: "Stopped")
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize("state", ["Running", None])
def test_silent_when_running_or_unknown(state):
    assert hook.decide("terraform apply tfplan", state_fn=lambda: state) is None


def test_state_not_queried_for_non_apply():
    def boom():
        raise AssertionError("power state queried")

    assert hook.decide("terraform plan", state_fn=boom) is None


def test_main_prints_ask_json(monkeypatch, capsys):
    monkeypatch.setattr(hook, "power_state", lambda: "Stopped")
    payload = {"tool_input": {"command": "terraform apply tfplan"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize("stdin", ["not json", "{}", '{"tool_input": null}'])
def test_main_silent_on_bad_or_empty_input(monkeypatch, capsys, stdin):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert hook.main() == 0
    assert capsys.readouterr().out == ""


def test_power_state_none_on_timeout(monkeypatch):
    monkeypatch.setattr(hook.shutil, "which", lambda _: "az")

    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired("az", 1)

    monkeypatch.setattr(hook.subprocess, "run", raise_timeout)
    assert hook.power_state() is None


def test_power_state_none_on_error_exit(monkeypatch):
    monkeypatch.setattr(hook.shutil, "which", lambda _: "az")
    monkeypatch.setattr(
        hook.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "err")
    )
    assert hook.power_state() is None
