"""First step of evals.yml: does this change need an eval run?

Writes ``run=true|false`` to $GITHUB_OUTPUT. Standard library only, because it runs before the
dependencies are installed: ``python3 evals/changed_paths.py``.

Fails towards running: if the base commit can't be determined or fetched, the answer is true.
The workflow file itself is not watched (docs/m-ai-plan.md lists the triggers): Dependabot
bumps its actions, and a Dependabot PR has no OIDC token to run the evals with.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path

# fnmatch: "*" also matches "/".
WATCHED = (
    "app/worker/gyazo_worker/prompt.py",
    "app/worker/gyazo_worker/overview*.py",
    "app/worker/gyazo_worker/processor*.py",
    "evals/*",
    "infra/terraform/modules/ai/*",  # model, version, SKU
    "deploy/manifests/worker-ai.env",  # source of the worker ConfigMap
)
IGNORED = ("evals/results/*",)  # recording a result must not start another run


def needs_eval(paths: Iterable[str]) -> list[str]:
    """The changed paths that need an eval run."""

    def hit(path: str, patterns: tuple[str, ...]) -> bool:
        return any(fnmatchcase(path, p) for p in patterns)

    return [p for p in paths if hit(p, WATCHED) and not hit(p, IGNORED)]


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(  # noqa: S603 - fixed program, no shell
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout


def base_commit(event: str, before: str, cwd: Path | None = None) -> str:
    """The commit to diff HEAD against.

    Pull request: HEAD is GitHub's merge commit, whose first parent is the base tip it was
    merged into. That is exact, while the event's base.sha can be older than the merge and
    would then blame the PR for changes already on main. Read from the raw commit object,
    because a shallow clone hides parents from rev-parse.
    Push: the branch tip before the push, so every commit of the push is covered.
    """
    if event == "pull_request":
        header = git("cat-file", "commit", "HEAD", cwd=cwd).split("\n\n", 1)[0]
        parents = [ln.split()[1] for ln in header.splitlines() if ln.startswith("parent ")]
        if len(parents) != 2:
            raise ValueError("HEAD is not a pull request merge commit")
        return parents[0]
    if event == "push" and before.strip("0"):
        return before
    raise ValueError(f"no base commit for event {event!r}")


def changed_files(base: str, cwd: Path | None = None) -> list[str]:
    git("fetch", "--quiet", "--no-tags", "--depth=1", "origin", base, cwd=cwd)
    # --no-renames: moving a watched file away lists its old path too. -z: no path quoting.
    out = git("diff", "--name-only", "--no-renames", "-z", base, "HEAD", cwd=cwd)
    return [p for p in out.split("\0") if p]


def decide(event: str, before: str, cwd: Path | None = None) -> tuple[bool, str]:
    try:
        hits = needs_eval(changed_files(base_commit(event, before, cwd), cwd))
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        detail = e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) else e
        return True, f"Evals needed: could not list the changed files ({detail})."
    if hits:
        return True, f"Evals needed: {len(hits)} watched file(s) changed, e.g. {hits[0]!r}."
    return False, "Evals skipped: no watched file changed, no model calls made."


def main() -> int:
    run, reason = decide(os.environ.get("EVENT_NAME", ""), os.environ.get("PUSH_BEFORE", ""))
    print(reason)
    for var, line in (
        ("GITHUB_OUTPUT", f"run={str(run).lower()}"),
        ("GITHUB_STEP_SUMMARY", reason),
    ):
        if path := os.environ.get(var):
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
