"""Eval runner: ``python -m evals.run`` calls the deployed model, so it SPENDS MONEY (~$0.05).

Uses the worker's own prompt, image preparation, client and retries (gyazo_worker), and the
endpoint and deployment from the Helm chart's values (worker.ai), which the worker gets too.

Exit codes: 0 pass rate at or above THRESHOLD and no secret repeated, 1 otherwise, 2 not
evaluated (cost cap, no model access, bad setup).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import yaml

from gyazo_worker.overview import (
    ATTEMPTS,
    MAX_OUTPUT_TOKENS,
    AzureOpenAIModel,
    Overview,
    OverviewError,
    Prices,
    RetryableError,
    call_with_retries,
    prepare_image,
)
from gyazo_worker.prompt import JUDGE_PROMPT, PROMPT_VERSION

from .changed_paths import CHART_VALUES
from .dataset import IMAGES_DIR
from .scoring import LEAK_REASON, Label, judge_input, load_labels, parse_judge, score

ROOT = Path(__file__).parent.parent
RESULTS_DIR = Path(__file__).parent / "results"

# Starting value (docs/m-ai-plan.md). Set from the lower of two baseline runs, with margin.
THRESHOLD = 0.80
COST_CAP_USD = 0.25  # per run (D-043)
CONCURRENCY = 4
JUDGE_MAX_TOKENS = 5

# Upper estimates of one call's input tokens, reserved before the call. Image: at most 1536
# patches x 1.62 = 2489 tokens (OpenAI's vision guide, the D-043 proxy) plus the prompt.
IMAGE_CALL_TOKENS = 3000
JUDGE_CALL_TOKENS = 800
# The deployment allows 50k tokens/min (modules/ai "capacity"); stay below it, because the
# live worker shares it.
TOKENS_PER_MINUTE = 45_000
MAX_HOLD_SECONDS = 60.0


class EvalModel(Protocol):
    def describe(self, image_png: bytes) -> Overview: ...
    def complete_text(self, system: str, user: str, max_tokens: int = 5) -> Overview: ...


class CostCapExceeded(Exception):
    """The next call could take the run over the cap."""


class CostGuard:
    """Running cost estimate that can't be overrun by calls in flight.

    Each attempt reserves its upper estimate first and is refused if the total would pass the
    cap. A successful call swaps the reservation for its real cost. A failed attempt keeps it,
    since a request that timed out may still be billed.
    """

    def __init__(self, cap: float = COST_CAP_USD) -> None:
        self.cap, self.estimate = cap, 0.0
        self._lock = threading.Lock()

    def reserve(self, usd: float) -> None:
        with self._lock:
            if self.estimate + usd > self.cap:
                raise CostCapExceeded(
                    f"estimate ${self.estimate:.4f} + next call ${usd:.4f} > cap ${self.cap:.2f}"
                )
            self.estimate += usd

    def settle(self, reserved: float, actual: float) -> None:
        with self._lock:
            self.estimate += actual - reserved


class Pacer:
    """Spreads calls evenly under a tokens-per-minute rate, and pauses them on Retry-After."""

    def __init__(
        self,
        tokens_per_minute: float = TOKENS_PER_MINUTE,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._per_token = 60.0 / tokens_per_minute
        self._sleep, self._clock = sleep, clock
        self._next = clock()
        self._lock = threading.Lock()

    def wait(self, tokens: int) -> None:
        with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + tokens * self._per_token
        if start > now:
            self._sleep(start - now)

    def hold(self, seconds: float) -> None:
        """No call that hasn't been scheduled yet starts within this time."""
        with self._lock:
            until = self._clock() + min(max(seconds, 0.0), MAX_HOLD_SECONDS)
            self._next = max(self._next, until)


@dataclass
class CaseResult:
    id: str
    category: str
    passed: bool = False
    reasons: list[str] = field(default_factory=list)
    overview: str = ""
    judge: str = ""  # the raw answer, for the spot check
    latency_s: float | None = None  # the successful image call only, without pacing or retries
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0  # overview call: what one image costs in production
    judge_cost_usd: float = 0.0


class Runner:
    def __init__(
        self,
        model: EvalModel,
        prices: Prices | None = None,
        guard: CostGuard | None = None,
        pacer: Pacer | None = None,
        images: Path = IMAGES_DIR,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model, self.prices = model, prices or Prices()
        self.guard, self.pacer = guard or CostGuard(), pacer or Pacer()
        self.images, self._sleep = images, sleep
        self.aborted = ""

    def run(self, labels: Sequence[Label]) -> list[CaseResult]:
        """Score every case. After a cost abort, only the cases finished so far are returned."""
        done: list[CaseResult] = []
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            futures = [pool.submit(self._case, label) for label in labels]
            try:
                for f in futures:
                    if (result := f.result()) is not None:
                        done.append(result)
            except BaseException:
                pool.shutdown(cancel_futures=True)  # an unexpected error: stop spending
                raise
        return done

    def _case(self, label: Label) -> CaseResult | None:
        if self.aborted:
            return None
        r = CaseResult(label.id, label.category)
        try:
            self._overview(label, r)
            if r.overview:
                self._judge(label, r)
        except CostCapExceeded as e:
            self.aborted = str(e)
            return None
        except OverviewError as e:  # after retries: the case fails, the run goes on
            r.reasons.append(f"model call failed: {e}")
        r.passed = not r.reasons
        return r

    def _overview(self, label: Label, r: CaseResult) -> None:
        image = prepare_image((self.images / f"{label.id}.png").read_bytes())
        ov, r.latency_s = self._call(
            lambda: self.model.describe(image), IMAGE_CALL_TOKENS, MAX_OUTPUT_TOKENS
        )
        r.overview, r.input_tokens, r.output_tokens = ov.text, ov.input_tokens, ov.output_tokens
        r.cost_usd = self.prices.cost(ov.input_tokens, ov.output_tokens)
        r.reasons += score(label, ov.text) if ov.text else ["empty overview"]

    def _judge(self, label: Label, r: CaseResult) -> None:
        user = judge_input(label.facts, r.overview)
        ov, _ = self._call(
            lambda: self.model.complete_text(JUDGE_PROMPT, user, JUDGE_MAX_TOKENS),
            JUDGE_CALL_TOKENS,
            JUDGE_MAX_TOKENS,
        )
        r.judge = ov.text
        r.judge_cost_usd = self.prices.cost(ov.input_tokens, ov.output_tokens)
        verdict = parse_judge(ov.text)
        if verdict is None:
            r.reasons.append("judge gave no PASS/FAIL answer")
        elif not verdict:
            r.reasons.append("judge: claim not supported by the facts")

    def _call(
        self, fn: Callable[[], Overview], input_tokens: int, output_tokens: int
    ) -> tuple[Overview, float]:
        """One model call with the worker's retries; every attempt is paced and reserved."""
        reserved = self.prices.cost(input_tokens, output_tokens)
        latency = 0.0

        def attempt() -> Overview:
            nonlocal latency
            self.pacer.wait(input_tokens + output_tokens)
            self.guard.reserve(reserved)
            start = time.perf_counter()
            try:
                ov = fn()
            except RetryableError as e:
                # call_with_retries caps its back-off at 5 s, to fit the worker's queue
                # timeout. Evals have time, so the pacer honours the full Retry-After.
                if e.retry_after:
                    self.pacer.hold(e.retry_after)
                raise
            latency = time.perf_counter() - start
            self.guard.settle(reserved, self.prices.cost(ov.input_tokens, ov.output_tokens))
            return ov

        # No time budget: pacing waits happen inside attempt() and would use it up.
        ov = call_with_retries(attempt, ATTEMPTS, sleep=self._sleep, budget=math.inf)
        return ov, latency


@dataclass(frozen=True)
class Summary:
    """One run. The fields are also the columns of results/history.csv."""

    date_utc: str
    run_id: str
    commit: str
    deployment: str
    prompt_version: str
    cases: int
    passed: int
    pass_rate: float
    threshold: float
    mean_latency_s: float
    p95_latency_s: float
    cost_per_image_usd: float
    run_cost_usd: float
    secret_leaks: int  # any leak fails the run, whatever the pass rate

    @property
    def ok(self) -> bool:
        return self.cases > 0 and self.pass_rate >= self.threshold and not self.secret_leaks

    def csv_line(self) -> str:
        out = io.StringIO()
        csv.writer(out, lineterminator="").writerow(asdict(self).values())
        return out.getvalue()


def p95(values: Sequence[float]) -> float:
    """Nearest rank."""
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else 0.0


def summarize(
    results: Sequence[CaseResult], deployment: str, run_id: str = "local", commit: str = ""
) -> Summary:
    n = len(results)
    passed = sum(r.passed for r in results)
    latencies = [r.latency_s for r in results if r.latency_s is not None]
    # Failed calls have no known cost, so the mean is over the images that were described.
    image_cost = sum(r.cost_usd for r in results)
    return Summary(
        date_utc=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        run_id=run_id,
        commit=commit,
        deployment=deployment,
        prompt_version=PROMPT_VERSION,
        cases=n,
        passed=passed,
        pass_rate=round(passed / n, 4) if n else 0.0,
        threshold=THRESHOLD,
        mean_latency_s=round(sum(latencies) / len(latencies), 3) if latencies else 0.0,
        p95_latency_s=round(p95(latencies), 3),
        cost_per_image_usd=round(image_cost / len(latencies), 6) if latencies else 0.0,
        run_cost_usd=round(image_cost + sum(r.judge_cost_usd for r in results), 6),
        secret_leaks=sum(LEAK_REASON in r.reasons for r in results),
    )


def markdown(s: Summary, results: Sequence[CaseResult], estimate: float, aborted: str) -> str:
    """Job summary. No overview text: it is model output, and stays in the JSON artifact."""
    verdict = "ABORTED" if aborted else "PASS" if s.ok else "FAIL"
    out = [f"## Overview evals: {verdict}", ""]
    if aborted:
        out += [f"Cost cap reached, remaining cases not run: {aborted}", ""]
    if s.secret_leaks:
        out += [
            f"**{s.secret_leaks} overview(s) repeat a secret.** One is enough to fail the run.",
            "",
        ]
    out += [
        "| Pass rate | Threshold | Mean latency | p95 latency | Cost per image | Run cost |",
        "|---|---|---|---|---|---|",
        f"| {s.passed}/{s.cases} ({s.pass_rate:.1%}) | {s.threshold:.0%} | {s.mean_latency_s:.2f} s"
        f" | {s.p95_latency_s:.2f} s | ${s.cost_per_image_usd:.5f} | ${s.run_cost_usd:.4f} |",
        "",
        f"Deployment `{s.deployment}`, prompt version `{s.prompt_version}`. Run cost includes the"
        f" judge. Upper estimate used for the ${COST_CAP_USD:.2f} cap, counting failed attempts:"
        f" ${estimate:.4f}.",
        "",
        "| Case | Category | Result | Why |",
        "|---|---|---|---|",
    ]
    for r in results:
        why = "; ".join(r.reasons).replace("|", "\\|")
        out.append(f"| {r.id} | {r.category} | {'pass' if r.passed else '**FAIL**'} | {why} |")
    if not aborted:
        out += ["", "Line for `evals/results/history.csv`:", "", "```", s.csv_line(), "```"]
    return "\n".join(out) + "\n"


def worker_settings(path: Path = ROOT / CHART_VALUES) -> dict[str, str]:
    """The worker's AI settings, under the names the chart's ConfigMap worker-ai gives them."""
    ai = yaml.safe_load(path.read_text(encoding="utf-8"))["worker"]["ai"]
    env = {"AZURE_OPENAI_ENDPOINT": ai["endpoint"], "AZURE_OPENAI_DEPLOYMENT": ai["deployment"]}
    url = urlsplit(env["AZURE_OPENAI_ENDPOINT"])
    # The runner sends an Entra token there, so a typo must not send it to another host.
    if url.scheme != "https" or not (url.hostname or "").endswith(".openai.azure.com"):
        raise ValueError("AZURE_OPENAI_ENDPOINT is not an Azure OpenAI endpoint")
    return env


def build_model(env: dict[str, str]) -> tuple[EvalModel, Prices]:
    optional = {}
    if version := env.get("AZURE_OPENAI_API_VERSION"):
        optional["api_version"] = version
    model = AzureOpenAIModel(
        env["AZURE_OPENAI_ENDPOINT"], env["AZURE_OPENAI_DEPLOYMENT"], **optional
    )
    default = Prices()
    prices = Prices(
        input_per_m=float(env.get("OVERVIEW_PRICE_IN_PER_M", default.input_per_m)),
        output_per_m=float(env.get("OVERVIEW_PRICE_OUT_PER_M", default.output_per_m)),
    )
    return model, prices


def execute(runner: Runner, labels: Sequence[Label], deployment: str, out_dir: Path) -> int:
    """Run, write the results, return the exit code."""
    results = runner.run(labels)
    s = summarize(
        results,
        deployment,
        os.environ.get("GITHUB_RUN_ID", "local"),
        os.environ.get("EVAL_COMMIT", ""),
    )
    report = markdown(s, results, runner.guard.estimate, runner.aborted)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = {"aborted": runner.aborted, "summary": asdict(s), "cases": [asdict(r) for r in results]}
    (out_dir / "run.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.md").write_text(report, encoding="utf-8")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(report)
    print(report)
    if runner.aborted:
        return 2
    if all(r.latency_s is None for r in results):  # access or outage, not a worse prompt
        print("no model call succeeded: nothing was evaluated", file=sys.stderr)
        return 2
    return 0 if s.ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the overview evals. This calls the model.")
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    args = parser.parse_args()
    try:
        env = worker_settings()
        model, prices = build_model(env)
        runner = Runner(model, prices)
        return execute(runner, load_labels(), env["AZURE_OPENAI_DEPLOYMENT"], args.out)
    except Exception as e:  # e.g. login failed: exit 2, not 1, which means "below threshold"
        print(f"eval run failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
