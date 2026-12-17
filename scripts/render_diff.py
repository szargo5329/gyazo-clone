"""What would merging this PR deploy? Run by the "render diff (Helm chart)" job in pr.yml (D-051).

    uv run --only-group dev python scripts/render_diff.py [--base HEAD^1] [--head HEAD]

Renders deploy/helm/gyazo at both commits, as Argo CD does, and reports:

1. the diff of the two renders;
2. whether image digests are the only difference (a candidate for D-038 class 4);
3. whether every image that is new in the render was built by build.yml on main. If not, exit 1.

For 3 an image passes if main's own history of values.yaml already had it (a revert), or if a
"build.yml run <id>" comment in values.yaml names a build on main whose log says it pushed
exactly that image. It doesn't ask the registry, so it can't tell if the image was deleted since.

On a pull_request event HEAD is GitHub's test merge and HEAD^1 is main, so this compares main
before and after the merge. Needs git (full history), helm, GITHUB_REPOSITORY and GITHUB_TOKEN.
"""

from __future__ import annotations

import argparse
import difflib
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import yaml

CHART = "deploy/helm/gyazo"
VALUES = f"{CHART}/values.yaml"
APPLICATION = "deploy/argocd/application.yaml"
# The same placeholder as the "helm lint and render" step in pr.yml.
FAKE = "appInsights.connectionString=InstrumentationKey=00000000-0000-0000-0000-000000000000"
REPO = r"[a-z0-9]+\.azurecr\.io/gyazo-(api|worker|smoke)"
IMAGE = re.compile(REPO + r"@sha256:[0-9a-f]{64}")
IMAGE_LINE = re.compile(rf"^(\s*(?:- )?image: {REPO})@sha256:[0-9a-f]{{64}}$", re.MULTILINE)
# On main for two minutes in experiment 4 (#94), so it is in the history without ever existing.
NEVER_BUILT = "@sha256:" + "0" * 64
MAX_RUNS = 5  # runs looked up per PR; values.yaml names at most one per image
MAX_DIFF = 500_000  # GitHub drops a job summary over 1 MiB


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout  # noqa: S603, S607


def show(rev: str, path: str) -> str | None:
    """A file's text at a commit, or None if it isn't there."""
    if not git("ls-tree", "--full-tree", rev, "--", path):
        return None
    return git("show", f"{rev}:{path}").decode()


def argo_values(application: str | None) -> dict:
    """The chart values that Argo CD sets on top of values.yaml."""
    if application is None:
        return {}
    return yaml.safe_load(application)["spec"]["source"]["helm"].get("valuesObject") or {}


def render(rev: str, values: dict) -> str:
    """The chart at a commit, rendered. Empty if the commit has no chart."""
    if show(rev, f"{CHART}/Chart.yaml") is None:
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", rev, CHART))) as tar:
            tar.extractall(tmp, filter="data")  # refuses links that point outside tmp
        extra = Path(tmp, "argo-values.yaml")
        extra.write_text(yaml.safe_dump(values), encoding="utf-8")
        cmd = ["helm", "template", "gyazo", str(Path(tmp, CHART)), "--namespace", "gyazo"]
        cmd += ["--values", str(extra), "--set-literal", FAKE]
        # The chart comes from the PR: don't hand it the token.
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_TOKEN"}
        out = subprocess.run(cmd, capture_output=True, env=env)  # noqa: S603
    if out.returncode:
        sys.exit(f"helm template failed at {rev}: {out.stderr.decode(errors='replace')}")
    return out.stdout.decode().replace("\r\n", "\n")


def images(rendered: str) -> list[str]:
    """Every value of an ``image`` key, at any depth, in document order."""

    def walk(node: object) -> Iterator[str]:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "image" and isinstance(value, str):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    return [ref for doc in yaml.safe_load_all(rendered) for ref in walk(doc)]


def classify(old: str, new: str) -> str:
    """ "none", "digests" or "other". Compares text, so when in doubt it says "other"."""
    if old == new:
        return "none"
    # The registry and image name stay in the text, so a change to either counts as "other".
    if IMAGE_LINE.sub(r"\1", old) != IMAGE_LINE.sub(r"\1", new):
        return "other"

    # Only images() gets checked. An "image:" line inside a text block (a ConfigMap, an
    # annotation) isn't in it, so every changed line must be a changed image key.
    def changes(before: list[str], after: list[str]) -> list[tuple[str, str]]:
        return [(a, b) for a, b in zip(before, after, strict=True) if a != b]

    lines = [
        (a.partition("image: ")[2], b.partition("image: ")[2])
        for a, b in changes(old.split("\n"), new.split("\n"))
    ]
    old_keys, new_keys = images(old), images(new)
    if len(old_keys) != len(new_keys) or lines != changes(old_keys, new_keys):
        return "other"
    return "digests"


def refs_in_values(text: str) -> set[str]:
    """The images a values.yaml pins, written as the chart renders them."""
    block = yaml.safe_load(text)["images"]
    return {
        f"{block['registry']}/gyazo-{name}@{block[name]['digest']}"
        for name in ("api", "worker", "smoke")
    }


def deployed_before(base: str) -> set[str]:
    """Images pinned by any earlier state of main (first parent: merges only, not PR commits)."""
    refs: set[str] = set()
    for rev in git("log", "--first-parent", "--format=%H", base, "--", VALUES).decode().split():
        if text := show(rev, VALUES):
            refs |= refs_in_values(text)
    return {ref for ref in refs if not ref.endswith(NEVER_BUILT)}


def on_main(sha: str, base: str) -> bool:
    cmd = ["git", "merge-base", "--is-ancestor", sha, base]
    return subprocess.run(cmd, capture_output=True).returncode == 0  # noqa: S603


def pushed_by(
    run_id: str, ref: str, *, client: httpx.Client, repo: str, merged: Callable[[str], bool]
) -> str | None:
    """None if this build run on main pushed ``ref``, else the reason why that isn't shown."""
    resp = client.get(f"/repos/{repo}/actions/runs/{run_id}")
    if resp.status_code == 404:
        return f"run {run_id} doesn't exist in this repo"
    run = resp.raise_for_status().json()
    # head_branch alone isn't enough: a PR from a fork's own "main" has that name too.
    if (
        run["path"] != ".github/workflows/build.yml"
        or run["event"] not in ("push", "workflow_dispatch")
        or run["head_branch"] != "main"
        or not merged(run["head_sha"])
    ):
        return f"run {run_id} is not a run of build.yml on main"
    name = IMAGE.fullmatch(ref)[1]
    # filter=all: a re-run pushes a new digest, and the earlier one stays valid.
    resp = client.get(
        f"/repos/{repo}/actions/runs/{run_id}/jobs", params={"filter": "all", "per_page": 100}
    )
    reason = f"run {run_id} has no successful job that pushed gyazo-{name}"
    for job in resp.raise_for_status().json()["jobs"]:
        if job["name"] != f"push to ACR ({name})" or job["conclusion"] != "success":
            continue
        # Redirects to blob storage; httpx drops the token when the host changes.
        log = client.get(f"/repos/{repo}/actions/jobs/{job['id']}/logs")
        if log.status_code in (404, 410):
            reason = f"the log of run {run_id} is gone (GitHub keeps logs for 90 days)"
            continue
        # Each line is "<timestamp> <text>"; build.yml prints "pushed <image>" after the push.
        lines = log.raise_for_status().text.splitlines()
        if any(line.partition(" ")[2].strip() == f"pushed {ref}" for line in lines):
            return None
        reason = f"run {run_id} pushed a different gyazo-{name} image"
    return reason


def try_pushed_by(run_id: str, ref: str, **kwargs) -> str | None:
    """pushed_by, but trouble with the GitHub API is a reason too, so the summary gets written."""
    try:
        return pushed_by(run_id, ref, **kwargs)
    except httpx.HTTPStatusError as e:
        why = f"GitHub answered {e.response.status_code}"
    except httpx.HTTPError as e:
        why = f"GitHub couldn't be reached ({type(e).__name__})"
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        why = f"unexpected answer from GitHub ({type(e).__name__})"
    return couldnt_check(f"run {run_id}: {why}")


def couldnt_check(why: str) -> str:
    return f"couldn't check: {why}, re-run the job"


def check_image(
    ref: str, history: set[str], run_ids: list[str], pushed: Callable[[str, str], str | None]
) -> tuple[bool, str]:
    if not IMAGE.fullmatch(ref):
        return False, "not a digest of one of our three images, so it can't be checked"
    if ref in history:
        return True, "was pinned on `main` before"
    reasons = []
    for run_id in run_ids:
        reason = pushed(run_id, ref)
        if reason is None:
            return True, f"pushed by build run {run_id}"
        reasons.append(reason)
    return False, "; ".join(reasons) or 'values.yaml has no "build.yml run <id>" comment'


VERDICTS = {
    "none": "**No change in the render.** Merging this deploys nothing new.",
    "digests": "**Only image digests changed:** a class 4 candidate (D-038), if a fresh reviewer "
    "approved it and CI is green.",
    "other": "**More than image digests changed.** Read the diff: unless the rest is only labels, "
    "annotations or comments that class 4 allows, the owner has to approve this.",
}


def report(kind: str, checks: list[tuple[str, bool, str]], files: str, diff: str) -> str:
    verdict = VERDICTS[kind]
    if not all(ok for _, ok, _ in checks):
        verdict = "**Don't merge: `build.yml` on `main` isn't shown to have built a new image.**"
        if kind == "other":
            verdict += " " + VERDICTS[kind]
    out = ["## What merging this PR would deploy", "", verdict, ""]
    if checks:
        out += ["| New image | Built by `build.yml` on `main`? |", "|---|---|"]
        # A ref that isn't ours is free text from the PR. Keep it from breaking the table.
        out += [
            f"| `{re.sub(r'[^\w./:@-]', '?', ref)}` | {'Yes' if ok else '**NO**'}: {why} |"
            for ref, ok, why in checks
        ]
        out.append("")
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + "\n[cut: too long for a summary]\n"
    for title, lang, text in (("Changed chart files", "", files), ("Rendered diff", "diff", diff)):
        # A fence longer than any in the text, so the PR can't close it and add its own verdict.
        fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
        out += [f"### {title}", "", fence + lang, text.rstrip("\n") or "(none)", fence, ""]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="HEAD^1")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args()
    base, head = (
        git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()
        for rev in (args.base, args.head)
    )

    # Argo CD's settings are applied by hand, not by a merge, so main's copy counts for both.
    values = argo_values(show(base, APPLICATION))
    old, new = render(base, values), render(head, values)
    changed = sorted(set(images(new)) - set(images(old)))

    checks: list[tuple[str, bool, str]] = []
    if changed:
        history = deployed_before(base)
        found = re.findall(r"build\.yml run (\d{1,20})\b", show(head, VALUES) or "")
        run_ids = list(dict.fromkeys(found))[:MAX_RUNS]
        token = os.environ.get("GITHUB_TOKEN", "")
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        with httpx.Client(
            base_url="https://api.github.com",
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=True,
            timeout=30,
        ) as client:

            def pushed(run_id: str, ref: str) -> str | None:
                if not token or not repo:
                    return couldnt_check("GITHUB_TOKEN or GITHUB_REPOSITORY is not set")
                return try_pushed_by(
                    run_id, ref, client=client, repo=repo, merged=lambda sha: on_main(sha, base)
                )

            checks = [(ref, *check_image(ref, history, run_ids, pushed)) for ref in changed]

    kind = classify(old, new)
    files = git("diff", "--name-status", base, head, "--", CHART).decode()
    diff = "".join(
        difflib.unified_diff(old.splitlines(True), new.splitlines(True), "main", "after merge")
    )
    text = report(kind, checks, files, diff)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as f:
            f.write(text)
    # The log gets no text from the PR: the runner would obey a line such as "::error::".
    print(f"render: {kind}; new images: {len(checks)}")
    for ref, ok, why in checks:
        print(("PASS " if ok else "FAIL ") + f"{ref!r}: {why}")
    return 0 if all(ok for _, ok, _ in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
