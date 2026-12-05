"""PreToolUse hook (Bash): ask before an apply while the AKS cluster is Stopped.

M3 retro P11. A CI apply that touches AKS fails partway with 400 OperationNotAllowed when
the nightly stop has the cluster Stopped (run 46194847561); plan and validate can't see power
state. This hook only adds a confirmation prompt: it never blocks, and it stays silent when it
can't read the power state (az missing, not logged in, timeout), so it can't break other work.
"""

import json
import os
import re
import shutil
import subprocess
import sys

APPLY_RE = re.compile(
    r"\bterraform\b[^|;&]*\bapply\b|\bgh\s+workflow\s+run\b[^|;&]*\bapply\.ya?ml\b"
)
RESOURCE_GROUP = os.environ.get("GYAZO_AKS_RG", "rg-gyazo-dev")
CLUSTER = os.environ.get("GYAZO_AKS_NAME", "aks-gyazo-dev")
TIMEOUT_S = 25


def is_apply(command: str) -> bool:
    return bool(APPLY_RE.search(command))


def power_state() -> str | None:
    exe = shutil.which("az")
    if not exe:
        return None
    try:
        out = subprocess.run(  # noqa: S603 - argv from shutil.which, no shell
            [
                exe,
                "aks",
                "show",
                "-g",
                RESOURCE_GROUP,
                "-n",
                CLUSTER,
                "--query",
                "powerState.code",
                "-o",
                "tsv",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def decide(command: str, state_fn=power_state) -> dict | None:
    if not is_apply(command):
        return None
    if state_fn() != "Stopped":
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": (
                f"{CLUSTER} is Stopped (nightly stop). An apply that changes AKS config fails "
                "partway with OperationNotAllowed. Start the cluster first (aks-power, "
                "owner-approved), or confirm this apply doesn't touch AKS."
            ),
        }
    }


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    result = decide(command)
    if result:
        print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
