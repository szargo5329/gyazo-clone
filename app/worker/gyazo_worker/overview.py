"""AI screenshot overview (M-AI, D-043): image bytes in, short plain-text description out.

Runs after the thumbnail, on the bytes the worker already downloaded (no extra copy).
Never fails the job: an error marks only the overview failed, or schedules a later retry.

- Cache: SHA-256 of the image bytes → overview text, so a re-upload costs nothing.
- Bounded cost: ``max_tokens`` cap, image downscaled to a 1536 px long edge, and at most
  ``ATTEMPTS`` calls with a capped back-off. No retry starts once ``RETRY_BUDGET_SECONDS``
  have passed, which keeps the usual worst case near 35 s, inside the 60 s job visibility
  timeout. This is not a hard deadline: httpx timeouts are per phase (a slowly trickling
  response can run past 15 s) and the Entra token fetch has its own retries. If the job
  does outlive the visibility timeout, the message is redelivered and the overview may be
  paid for twice (known gap, docs/m-ai-plan.md).
- An empty answer is billed but not cached, so a re-upload of that image pays again.
- Secrets: the prompt alone didn't stop the model from repeating a visible password (D-046), so
  it lists the secrets it sees in a separate field and ``redact`` removes them from the text.
  The list is never stored or logged. A secret the model doesn't list can still get through.
- Later retries (``attempt``): a failure that may pass on its own (429, 5xx, timeout,
  connection or token error) is reported as ``transient``, and the worker schedules the
  overview again with a growing delay (worker.OVERVIEW_RETRY_DELAYS). A content filter,
  an image that can't be prepared or an answer that doesn't parse is final.
- Keyless: the model is called with an Entra token from the workload identity.
- Spans and logs carry no overview text and no image ID (D-040 redaction).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from azure.core.exceptions import AzureError
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from PIL import Image

from .metrics import WorkerMetrics
from .prompt import PROMPT_VERSION, RESPONSE_FORMAT, SYSTEM_PROMPT, USER_PROMPT

log = logging.getLogger("gyazo_worker.overview")
_tracer = trace.get_tracer("gyazo_worker")

MAX_EDGE = 1536  # long edge sent to the model; more pixels cost tokens, not accuracy
MAX_OUTPUT_TOKENS = 250  # the description plus the list of secrets
REDACTED = "[hidden]"
SECRET_PREFIX = 8  # this many characters from either end of a secret left means redaction failed
MAX_STORED_CHARS = 600  # hard cap on what reaches the table, whatever the model returns
TIMEOUT_SECONDS = 15.0  # per httpx phase (connect is 5 s), not a total deadline
CONNECT_TIMEOUT_SECONDS = 5.0
RETRY_BUDGET_SECONDS = 25.0  # no retry starts after this much time in the step
ATTEMPTS = 2  # one retry
MAX_BACKOFF_SECONDS = 5.0
DEFAULT_API_VERSION = "2024-10-21"
ENTRA_SCOPE = "https://cognitiveservices.azure.com/.default"  # an OAuth scope, not a secret


@dataclass(frozen=True)
class Overview:
    text: str
    input_tokens: int
    output_tokens: int


class OverviewError(Exception):
    """The model call failed for good (after retries, or not retryable)."""


class RetryableError(OverviewError):
    """429, 5xx, timeout or connection error: worth one more try."""

    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


@dataclass(frozen=True)
class OverviewResult:
    """One overview attempt: status "ready" or "failed"; ``transient`` only when failed."""

    status: str
    text: str = ""
    transient: bool = False


def is_transient(exc: BaseException) -> bool:
    """Could the same call succeed later? Model 429/5xx/timeouts, network and token errors.

    Token and network errors from azure-identity/azure-core happen before the model is
    called, so a retry costs nothing. Anything else (content filter, bad request, an image
    Pillow can't read) would fail the same way again.
    """
    return isinstance(exc, (RetryableError, AzureError))


class Model(Protocol):
    def describe(self, image_png: bytes) -> Overview: ...


class OverviewCache(Protocol):
    def get_cached_overview(self, digest: str) -> str | None: ...
    def put_cached_overview(self, digest: str, text: str) -> None: ...


@dataclass(frozen=True)
class Prices:
    """USD per 1M tokens (D-043, GlobalStandard gpt-4.1-mini, centralus)."""

    input_per_m: float = 0.40
    output_per_m: float = 1.60

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_m + output_tokens * self.output_per_m) / 1e6


def cache_key(data: bytes, model_name: str, prompt_version: str = PROMPT_VERSION) -> str:
    """SHA-256 over the image bytes, the model deployment and the prompt version.

    A new prompt or model therefore never serves an overview made by the old one.
    """
    h = hashlib.sha256()
    for part in (model_name.encode(), b"\0", prompt_version.encode(), b"\0", data):
        h.update(part)
    return h.hexdigest()


def prepare_image(data: bytes) -> bytes:
    """First frame, RGB, long edge at most MAX_EDGE, as PNG.

    Only called after the thumbnail processor accepted the bytes, so the pixel-count
    guard (processor.MAX_PIXELS) has already run.
    """
    with Image.open(io.BytesIO(data)) as img:
        img.seek(0)
        frame = img.convert("RGB")
    frame.thumbnail((MAX_EDGE, MAX_EDGE))
    out = io.BytesIO()
    frame.save(out, format="PNG", optimize=True)
    return out.getvalue()


def clean_text(text: str | None) -> str:
    """Collapse whitespace and cap the length. Rendering stays plain text in the UI."""
    return " ".join((text or "").split())[:MAX_STORED_CHARS]


def _alnum(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def redact(text: str, secrets: list[str]) -> str:
    """Replace each listed secret that stands alone in ``text``, however spaced, dashed or cased.

    Returns "" (no overview) if the start or end of a secret of SECRET_PREFIX or more letters
    and digits is still there, for example because the model shortened it. Known gaps: parts
    of shorter secrets, and secrets made only of punctuation (D-046).
    """
    for secret in sorted(secrets, key=len, reverse=True):
        chars = [re.escape(c) for c in secret if c.isalnum()]
        if not chars:
            continue
        # Whole values only, so a short one such as a CVV doesn't blank part of a longer number.
        pattern = r"(?<![^\W_])" + r"[\W_]*".join(chars) + r"(?![^\W_])"
        text = re.sub(pattern, REDACTED, text, flags=re.IGNORECASE)
    left = _alnum(text)
    for secret in secrets:
        s = _alnum(secret)
        if len(s) >= SECRET_PREFIX and (s[:SECRET_PREFIX] in left or s[-SECRET_PREFIX:] in left):
            return ""
    return text


def parse_description(content: str | None) -> str:
    """The description without secrets, or "" if the answer isn't the expected JSON."""
    try:
        answer = json.loads(content or "")
        secrets, description = answer["secrets"], answer["description"]
    except (ValueError, KeyError, TypeError):
        return ""
    if not isinstance(description, str) or not isinstance(secrets, list):
        return ""
    return redact(description, [str(s) for s in secrets])


def call_with_retries(
    fn: Callable[[], Overview],
    attempts: int = ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    budget: float = RETRY_BUDGET_SECONDS,
) -> Overview:
    """Call ``fn``; retry only RetryableError, at most ``attempts`` calls in total.

    A retry is skipped when it could only start after ``budget`` seconds.
    """
    start = clock()
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except RetryableError as e:
            if attempt == attempts:
                raise
            wait = min(
                max(e.retry_after if e.retry_after is not None else 1.0, 0.0), MAX_BACKOFF_SECONDS
            )
            if clock() - start + wait > budget:
                raise
            sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def _retry_after(exc: Any) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    value = headers.get("retry-after") if hasattr(headers, "get") else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None  # an HTTP date: fall back to the default back-off


class AzureOpenAIModel:
    """gpt-4.1-mini on Azure OpenAI with an Entra token (no API key, D-043)."""

    def __init__(
        self,
        endpoint: str,
        deployment: str,
        api_version: str = DEFAULT_API_VERSION,
        client: Any = None,
    ) -> None:
        if client is None:
            import openai
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider
            from openai import AzureOpenAI

            client = AzureOpenAI(
                azure_endpoint=endpoint,
                azure_ad_token_provider=get_bearer_token_provider(
                    DefaultAzureCredential(), ENTRA_SCOPE
                ),
                api_version=api_version,
                timeout=openai.Timeout(TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
                max_retries=0,  # retries are ours: bounded and capped (call_with_retries)
            )
        self._client = client
        self.deployment = deployment

    def describe(self, image_png: bytes) -> Overview:
        url = "data:image/png;base64," + base64.b64encode(image_png).decode("ascii")
        ov = self._complete(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": USER_PROMPT},
                        {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
                    ],
                },
            ],
            MAX_OUTPUT_TOKENS,
            response_format=RESPONSE_FORMAT,
        )
        # Empty text means failed, never unredacted text. The tokens still count as spent.
        return replace(ov, text=clean_text(parse_description(ov.text)))

    def complete_text(self, system: str, user: str, max_tokens: int = 5) -> Overview:
        """Text-only call, used by the eval judge."""
        ov = self._complete(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens,
        )
        return replace(ov, text=clean_text(ov.text))

    def _complete(
        self, messages: list[dict[str, Any]], max_tokens: int, **options: Any
    ) -> Overview:
        """One call. ``text`` is the raw answer: the callers parse and clean it."""
        import openai

        try:
            r = self._client.chat.completions.create(
                model=self.deployment,
                messages=messages,
                max_tokens=max_tokens,
                temperature=0,
                **options,
            )
        except (openai.RateLimitError, openai.InternalServerError) as e:
            raise RetryableError(type(e).__name__, _retry_after(e)) from e
        except (openai.APITimeoutError, openai.APIConnectionError) as e:
            raise RetryableError(type(e).__name__) from e
        except openai.APIError as e:
            raise OverviewError(type(e).__name__) from e
        usage = getattr(r, "usage", None)
        choice = r.choices[0] if r.choices else None
        text = (choice.message.content if choice else "") or ""
        # A structured answer that was cut off or filtered may still parse: don't trust it.
        if options and getattr(choice, "finish_reason", None) != "stop":
            text = ""
        return Overview(
            text=text,
            input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        )


class OverviewStep:
    """Cache lookup → model call → metrics. ``run`` never raises."""

    def __init__(
        self,
        model: Model,
        cache: OverviewCache,
        metrics: WorkerMetrics,
        prices: Prices | None = None,
        sleep: Callable[[float], None] = time.sleep,
        model_name: str = "",
    ) -> None:
        self._model, self._cache, self._m = model, cache, metrics
        self._prices = prices or Prices()
        self._sleep = sleep
        self._model_name = model_name

    def key(self, data: bytes) -> str:
        """The cache key for these bytes, stored on the image so a delete can find the row."""
        return cache_key(data, self._model_name)

    def run(self, data: bytes) -> tuple[str, str]:
        """Return (overview_status, text): ("ready", text) or ("failed", "")."""
        result = self.attempt(data)
        return result.status, result.text

    def attempt(self, data: bytes) -> OverviewResult:
        """One attempt (cache, then at most ATTEMPTS model calls). Never raises.

        Every attempt counts once in worker_overview_requests_total (ok | cache_hit |
        failed), whether it is the first one or a later retry the worker scheduled.
        """
        start = time.perf_counter()
        with _tracer.start_as_current_span("overview.generate", kind=SpanKind.INTERNAL) as span:
            if self._model_name:
                span.set_attribute("gen_ai.request.model", self._model_name)
            result, text, transient = self._run(data, span)
            span.set_attribute("gyazo.overview.result", result)  # ok | cache_hit | failed
            if result == "failed":
                span.set_attribute("gyazo.overview.transient", transient)
                span.set_status(Status(StatusCode.ERROR, "overview failed"))
        self._m.overview_requests.labels(result).inc()
        if result == "ok":
            self._m.overview_latency.observe(time.perf_counter() - start)
        if result == "failed":
            return OverviewResult("failed", "", transient)
        return OverviewResult("ready", text)

    def _run(self, data: bytes, span: trace.Span) -> tuple[str, str, bool]:
        """(result label, text, transient)."""
        digest = self.key(data)
        cached = self._cache_get(digest)
        if cached:
            return "cache_hit", cached, False
        try:
            image = prepare_image(data)
            ov = call_with_retries(lambda: self._model.describe(image), sleep=self._sleep)
        except Exception as e:  # never fail the job over an overview
            span.record_exception(e)
            transient = is_transient(e)
            log.warning("overview failed: %s (transient=%s)", type(e).__name__, transient)
            return "failed", "", transient
        cost = self._prices.cost(ov.input_tokens, ov.output_tokens)
        self._m.overview_tokens.labels("in").inc(ov.input_tokens)
        self._m.overview_tokens.labels("out").inc(ov.output_tokens)
        self._m.overview_cost.inc(cost)
        span.set_attribute("gen_ai.usage.input_tokens", ov.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", ov.output_tokens)
        span.set_attribute("gyazo.overview.cost_usd", cost)
        if not ov.text:  # unparseable, cut off, filtered or redacted away: final
            return "failed", "", False
        self._cache_put(digest, ov.text)
        return "ok", ov.text, False

    def _cache_get(self, digest: str) -> str | None:
        try:
            return self._cache.get_cached_overview(digest)
        except Exception:
            log.warning("overview cache read failed; calling the model")
            return None

    def _cache_put(self, digest: str, text: str) -> None:
        try:
            self._cache.put_cached_overview(digest, text)
        except Exception:
            log.warning("overview cache write failed; result still stored on the image")
