import subprocess
from pathlib import Path

import pytest
import yaml

from evals import changed_paths
from evals.changed_paths import CHART_VALUES, ai_settings, decide, needs_eval


@pytest.mark.parametrize(
    "path",
    [
        "app/worker/gyazo_worker/prompt.py",
        "app/worker/gyazo_worker/overview.py",
        "app/worker/gyazo_worker/overview_cache.py",
        "app/worker/gyazo_worker/processor.py",
        "evals/labels.yaml",
        "evals/images/tiny-server-log.png",
        "infra/terraform/modules/ai/variables.tf",
        "deploy/helm/gyazo/templates/configmap-worker-ai.yaml",
    ],
)
def test_watched(path):
    assert needs_eval(["README.md", path]) == [path]


@pytest.mark.parametrize(
    "path",
    [
        "docs/m-ai-plan.md",
        "evals/results/history.csv",
        "app/worker/gyazo_worker/worker.py",
        "app/worker/tests/test_overview.py",
        "infra/terraform/modules/aks/main.tf",
        "deploy/helm/gyazo/templates/worker.yaml",
        ".github/workflows/evals.yml",
    ],
)
def test_not_watched(path):
    assert needs_eval([path]) == []


def test_every_watched_pattern_matches_a_real_file():
    """A renamed file would otherwise silently stop triggering the evals."""
    root = changed_paths.Path(__file__).parents[2]
    files = [
        p.relative_to(root).as_posix()
        for d in ("app/worker", "evals", "infra", "deploy")
        for p in (root / d).rglob("*")
        if p.is_file()
    ]
    for pattern in changed_paths.WATCHED:
        assert any(changed_paths.fnmatchcase(f, pattern) for f in files), pattern


class Repo:
    """An origin with a base branch, and a depth-1 clone of it, as actions/checkout makes."""

    def __init__(self, tmp):
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        self.origin.mkdir()
        self.git("init", "-q", "-b", "main")
        # Let the clone fetch a commit by SHA, as github.com does.
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.base = self.commit("evals/labels.yaml", "1")

    def git(self, *args):
        cfg = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        return subprocess.run(  # noqa: S603
            ["git", *cfg, *args],  # noqa: S607
            cwd=self.origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, path, text):
        f = self.origin / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", path)
        return self.git("rev-parse", "HEAD")

    def checkout(self):
        url = self.origin.as_uri()  # file:// so that --depth applies
        subprocess.run(  # noqa: S603
            ["git", "clone", "-q", "--depth=1", url, str(self.clone)],  # noqa: S607
            check=True,
            capture_output=True,
        )
        return self.clone


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


@pytest.mark.parametrize(("path", "run"), [("evals/labels.yaml", True), ("docs/a.md", False)])
def test_push_covers_every_commit(repo, path, run):
    repo.commit(path, "2")
    repo.commit("README.md", "3")  # the last commit alone would not show the first
    assert decide("push", repo.base, repo.checkout())[0] is run


@pytest.mark.parametrize(("path", "run"), [("evals/new.py", True), ("docs/a.md", False)])
def test_pull_request_merge_commit(repo, path, run):
    repo.git("switch", "-q", "-c", "pr")
    repo.commit(path, "2")
    repo.git("switch", "-q", "main")
    repo.commit("evals/labels.yaml", "main moved on")  # not the PR's change
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "pr")
    assert decide("pull_request", "", repo.checkout())[0] is run


VALUES = """\
images:
  worker:
    digest: sha256:aaa
worker:
  # AI overview
  ai:
    endpoint: https://one.example/
    deployment: model-a
  resources:
    limits:
      cpu: "1"
"""


@pytest.mark.parametrize(
    ("old", "new", "run"),
    [
        ("sha256:aaa", "sha256:bbb", False),  # digest bump: no paid run
        ('cpu: "1"', 'cpu: "2"', False),
        ("# AI overview", "# reworded", False),
        ("model-a", "model-b", True),
        ("one.example", "two.example", True),
        ("    deployment: model-a\n", "    deployment: model-a\n    apiVersion: v1\n", True),
        ("  ai:", "  overview:", True),  # block renamed: can't tell, so run
    ],
)
def test_chart_values_count_only_for_the_ai_block(repo, old, new, run):
    base = repo.commit(CHART_VALUES, VALUES)
    changed = VALUES.replace(old, new)
    assert changed != VALUES
    repo.commit(CHART_VALUES, changed)
    assert decide("push", base, repo.checkout())[0] is run


def test_removing_the_chart_values_runs_the_evals(repo):
    base = repo.commit(CHART_VALUES, VALUES)
    repo.git("rm", "-q", CHART_VALUES)
    repo.git("commit", "-q", "-m", "rm")
    assert decide("push", base, repo.checkout())[0] is True


def test_ai_settings_finds_the_block_in_the_real_chart():
    """The text search must see the same settings as a YAML parser."""
    root = changed_paths.Path(__file__).parents[2]
    values = (root / CHART_VALUES).read_text(encoding="utf-8")
    assert yaml.safe_load("\n".join(ai_settings(values))) == yaml.safe_load(values)["worker"]["ai"]


def test_moving_a_watched_file_away_counts(repo):
    repo.git("mv", "evals/labels.yaml", "moved.yaml")
    repo.git("commit", "-q", "-m", "move")
    assert decide("push", repo.base, repo.checkout())[0] is True


@pytest.mark.parametrize(
    ("event", "before"),
    [
        ("push", "0" * 40),  # new branch
        ("push", "1" * 40),  # unknown commit, e.g. after a force push
        ("push", ""),
        ("pull_request", ""),  # HEAD is not a merge commit
        ("other", ""),
    ],
)
def test_unknown_base_runs_the_evals(repo, event, before):
    assert decide(event, before, repo.checkout())[0] is True


def test_main_writes_the_step_output(tmp_path, monkeypatch):
    out, step = tmp_path / "out", tmp_path / "step"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    for run, why in ((True, "Evals needed"), (False, "Evals skipped")):
        out.unlink(missing_ok=True)
        monkeypatch.setattr(changed_paths, "decide", lambda *a, r=run, w=why: (r, w))
        assert changed_paths.main() == 0
        assert out.read_text() == f"run={str(run).lower()}\n"
    assert "Evals skipped" in step.read_text()


def test_argo_cd_does_not_override_the_ai_settings():
    """The evals read the chart's worker.ai, so an override here would deploy an untested model."""
    app = Path(__file__).parents[2] / "deploy" / "argocd" / "application.yaml"
    helm = yaml.safe_load(app.read_text(encoding="utf-8"))["spec"]["source"]["helm"]
    assert set(helm) <= {"releaseName", "valuesObject"}, "another way to pass values: check it too"
    assert "worker" not in helm["valuesObject"]
