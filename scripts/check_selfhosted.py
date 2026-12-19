"""Fail if a workflow could put untrusted code on the self-hosted runner (D-044, D-055).

A job "uses the runner" when its runs-on names the `self-hosted` or `gyazo-runner` label, or
is an expression (can't be checked, so it counts). Such a job is allowed only when:
- its workflow is triggered only by workflow_dispatch, schedule, or push to exactly `main`
  (no pull_request, pull_request_target, workflow_run, workflow_call or any other trigger);
- the job has `if:` containing github.ref == 'refs/heads/main' (a dispatch can name any ref);
- the job runs in the `runner` environment (owner approval, main-only branch policy).

Detective, not preventive (D-044): a pull request runs its own copy of the workflows, and a
branch push may not run this check at all. Usage: check_selfhosted.py [workflow dir].
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

RUNNER_LABELS = {"self-hosted", "gyazo-runner"}
SAFE_TRIGGERS = {"workflow_dispatch", "schedule", "push"}
MAIN_GUARD = "github.ref == 'refs/heads/main'"
ENVIRONMENT = "runner"


def _triggers(doc: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {t: None for t in on}
    return on or {}


def _labels(runs_on) -> set[str] | None:
    """The job's runner labels, or None when they can't be known statically."""
    if isinstance(runs_on, str):
        return None if "${{" in runs_on else {runs_on}
    if isinstance(runs_on, list):
        if any(not isinstance(x, str) or "${{" in x for x in runs_on):
            return None
        return set(runs_on)
    if isinstance(runs_on, dict):  # {group: ..., labels: ...}: groups are self-hosted only
        return None
    return set()


def _trigger_problems(triggers: dict) -> list[str]:
    problems = []
    for name, spec in triggers.items():
        if name not in SAFE_TRIGGERS:
            problems.append(f"trigger `{name}` is not allowed")
        elif name == "push":
            spec = spec or {}
            if spec.get("branches") != ["main"] or "branches-ignore" in spec or "tags" in spec:
                problems.append("push must be limited to `branches: [main]` with no tags")
    return problems


def check(path: Path) -> list[str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    findings = []
    trigger_problems = _trigger_problems(_triggers(doc))
    for job_id, job in (doc.get("jobs") or {}).items():
        labels = _labels((job or {}).get("runs-on"))
        if labels is not None and not labels & RUNNER_LABELS:
            continue
        where = f"{path.name}: job `{job_id}`"
        why = "uses the self-hosted runner" if labels else "has a runs-on that can't be checked"
        findings += [f"{where} {why}, but {p}" for p in trigger_problems]
        if MAIN_GUARD not in str(job.get("if", "")):
            findings.append(f"{where} {why}, but has no `if: {MAIN_GUARD}` guard")
        env = job.get("environment")
        if (env.get("name") if isinstance(env, dict) else env) != ENVIRONMENT:
            findings.append(f"{where} {why}, but doesn't run in the `{ENVIRONMENT}` environment")
    return findings


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".github/workflows")
    files = sorted([*root.glob("*.yml"), *root.glob("*.yaml")])
    if not files:
        print(f"no workflow files in {root}")
        return 1
    findings = [f for p in files for f in check(p)]
    for f in findings:
        print(f"::error::{f}")
    print(f"checked {len(files)} workflow file(s): {len(findings)} problem(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
