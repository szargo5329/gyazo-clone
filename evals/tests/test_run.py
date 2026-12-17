"""Runner with a fake model: exit codes, cost cap, retries, pacing. No network, no spend."""

import csv
import json
import re
import threading

import pytest

from evals import run as evals_run
from evals.run import (
    COST_CAP_USD,
    IMAGE_CALL_TOKENS,
    JUDGE_CALL_TOKENS,
    THRESHOLD,
    CostCapExceeded,
    CostGuard,
    Pacer,
    Runner,
    execute,
    p95,
    worker_settings,
)
from evals.scoring import Label, load_labels
from gyazo_worker.overview import ATTEMPTS, Overview, OverviewError, Prices, RetryableError
from gyazo_worker.prompt import JUDGE_PROMPT

# Real images (the runner opens them), trivial facts: each overview says "ok" or it fails.
LABELS = [Label(label.id, label.category, ("ok",), ("f",)) for label in load_labels()]


class FakeModel:
    """The first ``bad`` overviews miss the required fact."""

    def __init__(self, bad=0, judge="PASS", tokens=(2000, 50), errors=()):
        self.bad, self.judge, self.tokens = bad, judge, tokens
        self.errors = list(errors)
        self.images = self.judged = 0
        self._lock = threading.Lock()

    def describe(self, image_png):
        with self._lock:
            self.images += 1
            n = self.images
            error = self.errors.pop(0) if self.errors else None
        if error:
            raise error
        assert image_png.startswith(b"\x89PNG")
        return Overview("nope" if n <= self.bad else "ok", *self.tokens)

    def complete_text(self, system, user, max_tokens=5):
        with self._lock:
            self.judged += 1
        assert system == JUDGE_PROMPT
        assert user.startswith("Facts:\n- f\n\nDescription:\n")
        return Overview(self.judge, 300, 1)


def make(model, **kw):
    return Runner(model, pacer=Pacer(sleep=lambda s: None), sleep=lambda s: None, **kw)


@pytest.fixture(autouse=True)
def no_ci_env(monkeypatch):
    for var in ("GITHUB_STEP_SUMMARY", "GITHUB_RUN_ID", "EVAL_COMMIT"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize(("bad", "code"), [(0, 0), (6, 0), (7, 1), (30, 1)])
def test_exit_code_at_the_threshold(tmp_path, bad, code):
    assert THRESHOLD == 0.80  # 24 of 30
    model = FakeModel(bad=bad)
    assert execute(make(model), LABELS, "fake-model", tmp_path) == code
    assert (model.images, model.judged) == (30, 30)


def test_one_leaked_secret_fails_the_run_above_the_threshold(tmp_path):
    first = LABELS[0]
    leaky = Label(first.id, first.category, ("ok",), ("f",), secrets=("ok",))
    assert execute(make(FakeModel()), [leaky, *LABELS[1:]], "fake-model", tmp_path) == 1
    s = json.loads((tmp_path / "run.json").read_text())["summary"]
    assert (s["passed"], s["secret_leaks"]) == (29, 1)


@pytest.mark.parametrize("judge", ["FAIL", "maybe", ""])
def test_judge_fail_or_unusable_answer_fails_the_case(tmp_path, judge):
    assert execute(make(FakeModel(judge=judge)), LABELS, "fake-model", tmp_path) == 1


def test_results_and_job_summary(tmp_path, monkeypatch):
    step = tmp_path / "step.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    execute(make(FakeModel(bad=3)), LABELS, "fake-model", tmp_path)
    data = json.loads((tmp_path / "run.json").read_text())
    s = data["summary"]
    assert (s["cases"], s["passed"], s["pass_rate"]) == (30, 27, 0.9)
    assert s["cost_per_image_usd"] == pytest.approx(Prices().cost(2000, 50))
    assert s["run_cost_usd"] == pytest.approx(30 * Prices().cost(2300, 51), abs=1e-6)
    assert s["p95_latency_s"] >= 0
    text = step.read_text()
    for part in ("27/30 (90.0%)", "Mean latency", "p95 latency", "Cost per image", "**FAIL**"):
        assert part in text
    assert "nope" not in text  # model output stays in the artifact

    header = next(csv.reader((evals_run.RESULTS_DIR / "history.csv").open()))
    assert header == list(s)
    line = next(ln for ln in text.splitlines() if ln.startswith("20") and ",123," in ln)
    assert len(next(csv.reader([line]))) == len(header)


def test_cost_cap_aborts_the_run(tmp_path):
    # Each image really costs $0.0401, 33 times the reservation: 6 fit, then no more calls.
    model = FakeModel(tokens=(100_000, 50))
    runner = make(model)
    assert execute(runner, LABELS, "fake-model", tmp_path) == 2
    assert model.images < 30
    # Only calls already in flight can pass the cap, and only if a reservation was too low.
    assert runner.guard.estimate <= COST_CAP_USD + evals_run.CONCURRENCY * 0.0402
    assert "ABORTED" in (tmp_path / "summary.md").read_text()
    assert json.loads((tmp_path / "run.json").read_text())["aborted"]


def test_cost_guard_refuses_before_the_call_and_keeps_failed_reservations():
    guard = CostGuard(cap=0.10)
    guard.reserve(0.06)
    with pytest.raises(CostCapExceeded):
        guard.reserve(0.05)
    guard.settle(0.06, 0.01)
    guard.reserve(0.05)  # a failed call is never settled
    assert guard.estimate == pytest.approx(0.06)


def test_worst_case_run_is_below_the_cap():
    """Every call failing once and retried still fits: the cap only trips on a wrong estimate."""
    p = Prices()
    per_case = p.cost(IMAGE_CALL_TOKENS, 150) + p.cost(JUDGE_CALL_TOKENS, 5)
    assert 30 * ATTEMPTS * per_case == pytest.approx(0.10608)
    assert 30 * ATTEMPTS * per_case < COST_CAP_USD


def test_retry_honours_the_full_retry_after_and_then_passes():
    sleeps = []
    model = FakeModel(errors=[RetryableError("RateLimitError", retry_after=20)])
    runner = Runner(model, pacer=Pacer(sleep=sleeps.append), sleep=lambda s: None)
    [result] = runner.run(LABELS[:1])
    assert result.passed
    assert model.images == 2
    assert pytest.approx(20, abs=1) in sleeps  # not the worker's 5 s cap


def test_model_errors_fail_the_case_not_the_run(tmp_path):
    model = FakeModel(errors=[OverviewError("BadRequestError")])
    runner = make(model)
    results = runner.run(LABELS)
    failed = [r for r in results if not r.passed]
    assert [r.reasons for r in failed] == [["model call failed: BadRequestError"]]
    assert model.images == 30  # not retryable
    assert model.judged == 29


def test_no_model_access_is_not_reported_as_below_threshold(tmp_path):
    model = FakeModel(errors=[OverviewError("PermissionDeniedError")] * 30)
    assert execute(make(model), LABELS, "fake-model", tmp_path) == 2


def test_unexpected_error_stops_the_run():
    model = FakeModel(errors=[RuntimeError("login failed")] * 30)
    with pytest.raises(RuntimeError):
        make(model).run(LABELS)
    assert model.judged == 0


def test_pacer_spreads_calls():
    now, sleeps = [0.0], []
    pacer = Pacer(tokens_per_minute=60_000, sleep=sleeps.append, clock=lambda: now[0])
    for _ in range(3):
        pacer.wait(3000)
    assert sleeps == [3.0, 6.0]
    pacer.hold(20)
    pacer.wait(1)
    assert sleeps[-1] == 20
    pacer.hold(10_000)  # a huge Retry-After is capped
    pacer.wait(1)
    assert sleeps[-1] == evals_run.MAX_HOLD_SECONDS


def test_p95_is_nearest_rank():
    assert p95([]) == 0
    assert p95([3.0]) == 3.0
    assert p95([float(i) for i in range(1, 31)]) == 29.0


def test_ci_login_is_the_only_credential_tried(monkeypatch):
    """The real azure-identity honours the value evals.yml sets (no token is requested)."""
    from azure.identity import DefaultAzureCredential

    workflow = (evals_run.ROOT / ".github" / "workflows" / "evals.yml").read_text(encoding="utf-8")
    assert "AZURE_TOKEN_CREDENTIALS: AzureCliCredential" in workflow
    monkeypatch.setenv("AZURE_TOKEN_CREDENTIALS", "AzureCliCredential")
    names = [type(c).__name__ for c in DefaultAzureCredential().credentials]
    assert names == ["AzureCliCredential"]


def test_worker_settings_match_the_chart():
    """The evals must use every setting the chart gives the worker."""
    chart = (evals_run.ROOT / evals_run.CHART_VALUES).parent
    template = (chart / "templates" / "configmap-worker-ai.yaml").read_text(encoding="utf-8")
    keys = re.findall(r"^  ([A-Z_]+): ", template.split("\ndata:\n")[1], re.MULTILINE)
    env = worker_settings()
    assert sorted(env) == sorted(keys)
    assert all(env.values())


def test_worker_settings_refuse_another_host(tmp_path):
    f = tmp_path / "values.yaml"
    f.write_text(
        "worker:\n  ai:\n    endpoint: https://openai.azure.com.example.com/\n    deployment: d\n"
    )
    with pytest.raises(ValueError, match="not an Azure OpenAI endpoint"):
        worker_settings(f)
