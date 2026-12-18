"""AI overview step (M-AI): cache, retries, metrics, worker integration. No network."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import httpx
import openai
import pytest
from PIL import Image, ImageFilter
from prometheus_client import CollectorRegistry

from gyazo_worker.metrics import WorkerMetrics
from gyazo_worker.overview import (
    ATTEMPTS,
    MAX_BACKOFF_SECONDS,
    MAX_EDGE,
    MAX_STORED_CHARS,
    AzureOpenAIModel,
    Overview,
    OverviewError,
    OverviewStep,
    Prices,
    RetryableError,
    cache_key,
    call_with_retries,
    clean_text,
    is_transient,
    parse_description,
    prepare_image,
    redact,
)
from gyazo_worker.processor import ThumbnailProcessor
from gyazo_worker.worker import (
    MAX_ATTEMPTS,
    MAX_OVERVIEW_ATTEMPTS,
    OVERVIEW_RETRY_DELAYS,
    AzureBackend,
    Job,
    decode_message,
    handle,
    job_id,
    overview_attempt,
)

from .test_worker import FakeBackend, image_bytes


class CachingBackend(FakeBackend):
    def __init__(self, blobs):
        super().__init__(blobs)
        self.cache: dict[str, str] = {}

    def get_cached_overview(self, digest):
        return self.cache.get(digest)

    def put_cached_overview(self, digest, text):
        self.cache[digest] = text

    def delete_cached_overview(self, digest):
        self.cache.pop(digest, None)


class FakeModel:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)  # Overview or exception, one per call
        self.calls = 0

    def describe(self, image_png):
        self.calls += 1
        Image.open(io.BytesIO(image_png)).verify()  # the step sends a real PNG
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


OK = Overview("A terminal showing a Python traceback: KeyError 'id'.", 2800, 40)


@pytest.fixture
def m() -> tuple[WorkerMetrics, CollectorRegistry]:
    registry = CollectorRegistry()
    return WorkerMetrics(registry), registry


def requests(registry, result):
    return registry.get_sample_value("worker_overview_requests_total", {"result": result})


def step(model, cache, metrics, sleeps=None):
    return OverviewStep(
        model,
        cache,
        metrics,
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
        model_name="gpt-4.1-mini",
    )


# --- pure helpers ----------------------------------------------------------------------


def test_prepare_image_bounds_long_edge_and_outputs_png():
    out = prepare_image(image_bytes("JPEG", size=(4000, 1000)))
    with Image.open(io.BytesIO(out)) as img:
        assert img.format == "PNG"
        assert max(img.size) == MAX_EDGE


def test_prepare_image_takes_first_frame_of_animation():
    out = prepare_image(image_bytes("GIF", frames=3))
    with Image.open(io.BytesIO(out)) as img:
        assert getattr(img, "n_frames", 1) == 1


def test_clean_text_caps_length_and_collapses_whitespace():
    assert clean_text("a\n\n  b\tc") == "a b c"
    assert len(clean_text("x" * 5000)) == MAX_STORED_CHARS
    assert clean_text(None) == ""


def test_cache_key_changes_with_model_and_prompt_version():
    data = image_bytes("PNG")
    base = cache_key(data, "gpt-4.1-mini", "1")
    assert cache_key(data, "gpt-4.1-mini", "1") == base
    assert cache_key(data, "gpt-4.1-nano", "1") != base
    assert cache_key(data, "gpt-4.1-mini", "2") != base
    assert cache_key(data + b"x", "gpt-4.1-mini", "1") != base


def test_cache_key_never_looks_like_an_image_id():
    # Cache rows share the images table; the API only reads 22-char alphanumeric IDs.
    key = "ovh-" + cache_key(image_bytes("PNG"), "m")
    assert len(key) != 22 and "-" in key


def test_prices_cost():
    assert Prices(0.40, 1.60).cost(1_000_000, 1_000_000) == pytest.approx(2.0)
    assert Prices().cost(2800, 40) == pytest.approx(0.001184)


# --- retries (B7) ----------------------------------------------------------------------


def test_retry_is_bounded_and_backoff_capped():
    sleeps: list[float] = []
    calls = []

    def fn():
        calls.append(1)
        raise RetryableError("RateLimitError", retry_after=60)

    with pytest.raises(RetryableError):
        call_with_retries(fn, sleep=sleeps.append)
    assert len(calls) == ATTEMPTS == 2
    assert sleeps == [MAX_BACKOFF_SECONDS]  # Retry-After 60 s capped at 5 s


def test_no_retry_after_budget_is_spent():
    now = [0.0]
    calls = []

    def fn():
        calls.append(1)
        now[0] += 24.5  # a slow first attempt
        raise RetryableError("InternalServerError")

    with pytest.raises(RetryableError):
        call_with_retries(fn, sleep=lambda s: None, clock=lambda: now[0])
    assert len(calls) == 1  # 24.5 s + 1 s back-off would start past the 25 s budget


def test_retry_recovers_on_second_attempt():
    outcomes = [RetryableError("InternalServerError"), OK]
    assert call_with_retries(lambda: _pop(outcomes), sleep=lambda s: None) == OK


def test_non_retryable_error_is_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise OverviewError("BadRequestError")

    with pytest.raises(OverviewError):
        call_with_retries(fn, sleep=lambda s: None)
    assert len(calls) == 1


def _pop(outcomes):
    out = outcomes.pop(0)
    if isinstance(out, Exception):
        raise out
    return out


# --- SDK error mapping -----------------------------------------------------------------


def _response(status, headers=None):
    request = httpx.Request("POST", "https://example.invalid/openai")
    return httpx.Response(status, headers=headers or {}, request=request)


class FakeCompletions:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        return self.behaviour


def fake_client(behaviour):
    completions = FakeCompletions(behaviour)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


@pytest.mark.parametrize(
    ("exc", "retryable", "retry_after"),
    [
        (
            openai.RateLimitError("429", response=_response(429, {"retry-after": "3"}), body=None),
            True,
            3.0,
        ),
        (openai.InternalServerError("500", response=_response(500), body=None), True, None),
        (openai.APITimeoutError(request=httpx.Request("POST", "https://x.invalid")), True, None),
        (openai.APIConnectionError(request=httpx.Request("POST", "https://x.invalid")), True, None),
        (openai.BadRequestError("400", response=_response(400), body=None), False, None),
    ],
)
def test_sdk_errors_map_to_retryable_or_final(exc, retryable, retry_after):
    client, _ = fake_client(exc)
    model = AzureOpenAIModel("https://x.invalid", "gpt-4.1-mini", client=client)
    with pytest.raises(OverviewError) as info:
        model.describe(b"png")
    assert isinstance(info.value, RetryableError) is retryable
    if retryable:
        assert info.value.retry_after == retry_after


def answer(description, secrets=(), finish_reason="stop", usage=None):
    content = json.dumps({"secrets": list(secrets), "description": description})
    choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


def test_describe_sends_capped_deterministic_request_and_reads_usage():
    usage = SimpleNamespace(prompt_tokens=2790, completion_tokens=12)
    response = answer("  A login page.  ", usage=usage)
    client, completions = fake_client(response)
    out = AzureOpenAIModel("https://x.invalid", "gpt-4.1-mini", client=client).describe(b"png")
    assert out == Overview("A login page.", 2790, 12)
    kw = completions.kwargs
    assert kw["model"] == "gpt-4.1-mini"
    assert kw["max_tokens"] == 250 and kw["temperature"] == 0
    schema = kw["response_format"]["json_schema"]
    assert schema["strict"] and list(schema["schema"]["properties"]) == ["secrets", "description"]
    image_part = kw["messages"][1]["content"][1]
    assert image_part["image_url"]["url"].startswith("data:image/png;base64,")


KEY = "fake" * 5


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        (f"API_KEY={KEY} is set.", [KEY], "API_KEY=[hidden] is set."),
        ("Card 0000-1111-0000-1111.", ["0000 1111 0000 1111"], "Card [hidden]."),
        ("Key FakeFake FAKEfakefake!", [KEY], "Key [hidden]!"),
        ("CVV 123, order 91234.", ["123"], "CVV [hidden], order 91234."),
        (f"A {KEY} and {KEY}b.", [KEY, KEY + "b"], "A [hidden] and [hidden]."),
        ("A login page.", ["", "***"], "A login page."),
        ("The key starts with fakefakefa...", [KEY], ""),  # shortened: no overview at all
        ("The key ends in wxyz56789.", ["abcdefghijkwxyz56789"], ""),
        (f"prefix{KEY}", [KEY], ""),  # glued to other text: not a whole value, so fail closed
    ],
)
def test_redact(text, secrets, expected):
    assert redact(text, secrets) == expected


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "A login page.",
        '{"secrets": ["fakefake"], "descr',  # cut off by max_tokens
        '{"description": "A login page."}',
        '{"secrets": null, "description": "A login page."}',
        "[]",
    ],
)
def test_unexpected_answer_gives_no_overview(content):
    assert parse_description(content) == ""


def test_describe_removes_listed_secrets():
    client, _ = fake_client(answer(f"An editor with API_KEY={KEY}.", [KEY]))
    out = AzureOpenAIModel("https://x.invalid", "gpt-4.1-mini", client=client).describe(b"png")
    assert out.text == "An editor with API_KEY=[hidden]."


@pytest.mark.parametrize("finish_reason", ["length", "content_filter", None])
def test_unfinished_answer_gives_no_overview_but_counts_tokens(finish_reason):
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2)
    client, _ = fake_client(answer("A login page.", finish_reason=finish_reason, usage=usage))
    out = AzureOpenAIModel("https://x.invalid", "gpt-4.1-mini", client=client).describe(b"png")
    assert out == Overview("", 10, 2)


# --- the step (B6) ---------------------------------------------------------------------


def test_step_calls_model_once_then_serves_cache(m):
    metrics, registry = m
    backend = CachingBackend({})
    model = FakeModel([OK])
    data = image_bytes("PNG")
    s = step(model, backend, metrics)
    assert s.run(data) == ("ready", OK.text)
    assert s.run(data) == ("ready", OK.text)  # re-upload of the same bytes
    assert model.calls == 1
    assert requests(registry, "ok") == 1 and requests(registry, "cache_hit") == 1
    tokens_in = registry.get_sample_value("worker_overview_tokens_total", {"kind": "in"})
    assert tokens_in == OK.input_tokens  # the cache hit added no tokens
    cost = registry.get_sample_value("worker_overview_cost_usd_total")
    assert cost == pytest.approx(Prices().cost(OK.input_tokens, OK.output_tokens))


def test_step_failure_never_raises_and_counts_failed(m):
    metrics, registry = m
    sleeps: list[float] = []
    model = FakeModel([RetryableError("RateLimitError")] * ATTEMPTS)
    assert step(model, CachingBackend({}), metrics, sleeps).run(image_bytes("PNG")) == (
        "failed",
        "",
    )
    assert model.calls == ATTEMPTS
    assert requests(registry, "failed") == 1


def test_step_empty_answer_is_failed_and_not_cached(m):
    metrics, _ = m
    backend = CachingBackend({})
    s = step(FakeModel([Overview("", 2800, 0)]), backend, metrics)
    assert s.run(image_bytes("PNG")) == ("failed", "")
    assert backend.cache == {}


def test_step_survives_a_broken_cache(m):
    metrics, _ = m

    class BrokenCache:
        def get_cached_overview(self, digest):
            raise ConnectionError("table blip")

        def put_cached_overview(self, digest, text):
            raise ConnectionError("table blip")

    assert step(FakeModel([OK]), BrokenCache(), metrics).run(image_bytes("PNG")) == (
        "ready",
        OK.text,
    )


# --- worker integration (B7: the thumbnail never depends on the model) -----------------


def test_handle_writes_thumbnail_then_overview(m):
    metrics, _ = m
    backend = CachingBackend({"img/abc": image_bytes("PNG")})
    ov = step(FakeModel([OK]), backend, metrics)
    job = Job("abc", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor(), metrics, ov) == "done"
    record = backend.records["abc"]
    assert record["status"] == "ready" and record["thumb_blob"] == "thumb/abc.webp"
    assert record["overview_status"] == "ready" and record["overview"] == OK.text
    assert backend.cache == {record["overview_key"]: OK.text}  # a delete finds the row
    assert backend.deleted == [job]


def test_handle_model_down_still_finishes_job_with_thumbnail(m):
    metrics, _ = m
    backend = CachingBackend({"img/abc": image_bytes("PNG")})
    down = FakeModel([RetryableError("APIConnectionError")] * ATTEMPTS)
    job = Job("abc", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor(), metrics, step(down, backend, metrics)) == (
        "done"
    )
    record = backend.records["abc"]
    assert record["status"] == "ready"
    # Not failed yet: an overview-only retry is scheduled instead (see the retry tests).
    assert record["overview_status"] == "pending" and "overview" not in record
    assert backend.deleted == [job]  # the job itself is not redelivered over a model outage
    assert backend.sent == [("abc", 2, OVERVIEW_RETRY_DELAYS[2])]


def test_handle_without_overview_step_is_unchanged(m):
    metrics, _ = m
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    assert handle(Job("abc", 1, raw=None), backend, ThumbnailProcessor(), metrics) == "done"
    assert "overview_status" not in backend.records["abc"]


def test_blurry_image_is_still_sent(m):
    # Hard cases are judged by the eval suite; here only that preparation accepts them.
    img = Image.new("RGB", (1200, 800), "white").filter(ImageFilter.GaussianBlur(4))
    out = io.BytesIO()
    img.save(out, format="PNG")
    metrics, _ = m
    model = FakeModel([OK])
    assert step(model, CachingBackend({}), metrics).run(out.getvalue())[0] == "ready"
    assert model.calls == 1


def test_real_client_config_resolution(monkeypatch):
    # M4 rule: exercise the library's own config, not a mock. No network: the token
    # provider is lazy and nothing is sent until describe() is called.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    model = AzureOpenAIModel("https://oai.example.invalid/", "gpt-4.1-mini")
    client = model._client
    assert isinstance(client, openai.AzureOpenAI)
    assert client.max_retries == 0  # our own bounded retry is the only one
    assert client.timeout.read == 15.0 and client.timeout.connect == 5.0
    assert client._api_version == "2024-10-21"
    assert client.api_key in (None, "", "<missing API key>")  # Entra token only, no key
    assert "oai.example.invalid" in str(client.base_url)


def test_overview_from_env(monkeypatch, m):
    from gyazo_worker.worker import overview_from_env

    metrics, _ = m
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    assert overview_from_env(CachingBackend({}), metrics) is None
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://oai.example.invalid/")
    assert isinstance(overview_from_env(CachingBackend({}), metrics), OverviewStep)


# --- later retries of failed overviews (experiment 5 gap) -------------------------------
# A transient failure sends an overview-only message, delayed 2 then 10 minutes; at most
# MAX_OVERVIEW_ATTEMPTS attempts per image. The thumbnail is never redone.

DOWN = [RetryableError("APIConnectionError")] * ATTEMPTS  # one attempt's worth of failures
ID = "a" * 22


def retries(registry, result):
    return registry.get_sample_value("worker_overview_retries_total", {"result": result})


def uploaded(backend, metrics, model):
    """Run the upload's job (thumbnail + first overview attempt)."""
    job = Job(ID, 1, raw="upload")
    assert handle(job, backend, ThumbnailProcessor(), metrics, step(model, backend, metrics)) == (
        "done"
    )
    return backend.records[ID]


def deliver_retry(backend, metrics, model, dequeue_count=1):
    """Deliver the oldest overview retry message the way the queue would."""
    image_id, attempt, _ = backend.sent.pop(0)
    job = Job(image_id, dequeue_count, raw=f"retry-{attempt}", overview_attempt=attempt)
    return job, handle(job, backend, ThumbnailProcessor(), metrics, step(model, backend, metrics))


class SpyUploads(CachingBackend):
    def __init__(self, blobs):
        super().__init__(blobs)
        self.uploads = 0
        self.downloads = 0

    def upload_thumbnail(self, name, data):
        self.uploads += 1
        super().upload_thumbnail(name, data)

    def download(self, name):
        self.downloads += 1
        return super().download(name)


def test_transient_failure_schedules_retry_with_delay_and_attempt(m):
    metrics, registry = m
    backend = CachingBackend({f"img/{ID}": image_bytes("PNG")})
    model = FakeModel(DOWN)
    record = uploaded(backend, metrics, model)
    assert record["status"] == "ready" and record["thumb_blob"] == f"thumb/{ID}.webp"
    assert record["overview_status"] == "pending"
    assert backend.sent == [(ID, 2, 120)]
    assert model.calls == ATTEMPTS
    # The failed attempt still counts as failed, as WorkerOverviewFailing expects.
    assert requests(registry, "failed") == 1
    assert retries(registry, "scheduled") == 1 and retries(registry, "gave_up") == 0


@pytest.mark.parametrize(
    "outcome",
    [
        OverviewError("BadRequestError"),  # e.g. the content filter: a 400
        Overview("", 2800, 40),  # unparseable, cut off or redacted away
    ],
)
def test_permanent_failure_is_not_retried(m, outcome):
    metrics, registry = m
    backend = CachingBackend({f"img/{ID}": image_bytes("PNG")})
    model = FakeModel([outcome])
    record = uploaded(backend, metrics, model)
    assert record["overview_status"] == "failed"
    assert backend.sent == [] and model.calls == 1
    assert retries(registry, "scheduled") == 0 and retries(registry, "gave_up") == 0


def test_third_failure_stops_and_marks_failed(m):
    metrics, registry = m
    backend = SpyUploads({f"img/{ID}": image_bytes("PNG")})
    model = FakeModel(DOWN * MAX_OVERVIEW_ATTEMPTS)
    uploaded(backend, metrics, model)
    job2, outcome2 = deliver_retry(backend, metrics, model)
    assert outcome2 == "done" and backend.records[ID]["overview_status"] == "pending"
    assert backend.sent == [(ID, 3, 600)]  # growing delay
    job3, outcome3 = deliver_retry(backend, metrics, model)
    assert outcome3 == "done"
    assert backend.records[ID]["overview_status"] == "failed"
    assert backend.records[ID]["status"] == "ready"  # the image itself is fine
    assert backend.sent == []  # no fourth attempt
    assert model.calls == MAX_OVERVIEW_ATTEMPTS * ATTEMPTS  # the cost bound
    assert requests(registry, "failed") == MAX_OVERVIEW_ATTEMPTS
    assert retries(registry, "scheduled") == 2 and retries(registry, "gave_up") == 1
    assert backend.uploads == 1  # the thumbnail was made once, by the upload's job
    assert backend.deleted[-2:] == [job2, job3]


def test_retry_succeeds_and_stores_overview(m):
    metrics, registry = m
    backend = SpyUploads({f"img/{ID}": image_bytes("PNG")})
    model = FakeModel([*DOWN, OK])
    uploaded(backend, metrics, model)
    thumb = backend.blobs[f"thumb/{ID}.webp"]
    job, outcome = deliver_retry(backend, metrics, model)
    assert outcome == "done" and backend.deleted[-1] == job
    record = backend.records[ID]
    assert record["overview_status"] == "ready" and record["overview"] == OK.text
    assert backend.cache == {record["overview_key"]: OK.text}  # a delete still finds it
    assert backend.uploads == 1 and backend.blobs[f"thumb/{ID}.webp"] == thumb
    assert backend.sent == []
    assert requests(registry, "failed") == 1 and requests(registry, "ok") == 1


def test_retry_after_delete_is_a_no_op(m):
    metrics, _ = m
    backend = SpyUploads({f"img/{ID}": image_bytes("PNG")})
    model = FakeModel([*DOWN, OK])
    uploaded(backend, metrics, model)
    # The owner deletes the image (D-048) before the retry becomes visible.
    backend.gone = {ID}
    backend.blobs.clear()
    backend.records.clear()
    downloads = backend.downloads
    job, outcome = deliver_retry(backend, metrics, model)
    assert outcome == "dropped" and backend.deleted[-1] == job
    assert model.calls == ATTEMPTS  # the retry never called the model
    assert backend.downloads == downloads
    assert backend.records == {} and backend.blobs == {} and backend.cache == {}
    assert backend.sent == []


def test_delete_during_retry_removes_the_text_it_cached(m):
    metrics, _ = m
    backend = CachingBackend({f"img/{ID}": image_bytes("PNG")})

    class DeletedWhileDescribing(FakeModel):
        def describe(self, image_png):
            backend.gone = {ID}  # the delete lands during the model call
            return super().describe(image_png)

    uploaded(backend, metrics, FakeModel(DOWN))
    backend.records.clear()
    _, outcome = deliver_retry(backend, metrics, DeletedWhileDescribing([OK]))
    assert outcome == "dropped"
    assert backend.cache == {} and backend.records == {}  # no resurrected row or cache entry
    assert f"thumb/{ID}.webp" not in backend.blobs


def test_retry_that_cannot_be_sent_marks_failed_without_redelivery(m):
    metrics, registry = m
    backend = CachingBackend({f"img/{ID}": image_bytes("PNG")})
    backend.fail_enqueue = True
    record = uploaded(backend, metrics, FakeModel(DOWN))
    assert record["overview_status"] == "failed" and len(backend.deleted) == 1
    assert retries(registry, "gave_up") == 1


def test_poison_retry_marks_only_the_overview_failed(m):
    metrics, registry = m
    backend = CachingBackend({f"img/{ID}": image_bytes("PNG")})
    uploaded(backend, metrics, FakeModel(DOWN))
    model = FakeModel([])
    job, outcome = deliver_retry(backend, metrics, model, dequeue_count=MAX_ATTEMPTS + 1)
    assert outcome == "failed" and backend.deleted[-1] == job
    assert backend.records[ID]["overview_status"] == "failed"
    assert backend.records[ID]["status"] == "ready" and model.calls == 0


def test_retry_with_bad_attempt_number_is_dropped(m):
    metrics, registry = m
    backend = CachingBackend({})
    job = Job(ID, 1, raw=None, overview_attempt=MAX_OVERVIEW_ATTEMPTS + 1)
    model = FakeModel([])
    assert handle(job, backend, ThumbnailProcessor(), metrics, step(model, backend, metrics)) == (
        "dropped"
    )
    assert backend.deleted == [job] and backend.records == {} and model.calls == 0
    assert registry.get_sample_value("worker_jobs_total", {"result": "malformed"}) == 1


def b64json(body) -> str:
    import base64

    return base64.b64encode(json.dumps(body).encode()).decode()


@pytest.mark.parametrize(
    ("body", "valid", "attempt"),
    [
        ({"id": ID}, True, None),
        ({"id": ID, "overview_attempt": 2}, True, 2),
        ({"id": ID, "overview_attempt": 3}, True, 3),
        ({"id": ID, "overview_attempt": 1}, False, None),
        ({"id": ID, "overview_attempt": 4}, False, None),
        ({"id": ID, "overview_attempt": "2"}, False, None),
        ({"id": ID, "overview_attempt": 2.0}, False, None),
        ({"id": ID, "overview_attempt": True}, False, None),
        ({"id": ID, "overview_attempt": None}, False, None),
    ],
)
def test_overview_attempt_is_validated(body, valid, attempt):
    assert overview_attempt(body) == (valid, attempt)


def test_malformed_retry_messages_are_dropped_by_receive(m):
    metrics, registry = m
    good = {"id": ID, "overview_attempt": 2}
    bad = [{"id": ID, "overview_attempt": 9}, {"id": "x", "overview_attempt": 2}]

    class Queue:
        def __init__(self) -> None:
            self.deleted = []

        def receive_messages(self, **kwargs):
            return [
                SimpleNamespace(id=f"m{i}", content=b64json(body), dequeue_count=1)
                for i, body in enumerate([*bad, good])
            ]

        def delete_message(self, msg) -> None:
            self.deleted.append(msg.id)

    backend = AzureBackend.__new__(AzureBackend)  # skip __init__: no Azure clients
    backend._queue, backend._visibility, backend._metrics = Queue(), 60, metrics
    jobs = backend.receive(8)
    assert [(j.image_id, j.overview_attempt) for j in jobs] == [(ID, 2)]
    assert backend._queue.deleted == ["m0", "m1"]
    assert registry.get_sample_value("worker_jobs_total", {"result": "malformed"}) == 2


def test_azure_backend_sends_a_delayed_overview_only_message():
    from azure.storage.queue import TextBase64EncodePolicy

    sent = []
    policy = TextBase64EncodePolicy()
    policy.configure(require_encryption=False, key_encryption_key=None, resolver=None)

    class Queue:
        def send_message(self, content, visibility_timeout=None):
            sent.append((policy(content), visibility_timeout))  # what the client puts on the wire

    backend = AzureBackend.__new__(AzureBackend)
    backend._queue = Queue()
    backend.enqueue_overview_retry(ID, 2, 120)
    ((wire, delay),) = sent
    body = decode_message(wire)  # the worker's own receive path reads it back
    assert delay == 120
    assert job_id(body) == ID and overview_attempt(body) == (True, 2)
    assert set(body) <= {"id", "overview_attempt", "trace"}


def test_transient_errors_are_classified():
    from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError

    assert is_transient(RetryableError("RateLimitError"))
    assert is_transient(ServiceRequestError("dns"))
    assert is_transient(ClientAuthenticationError("token endpoint down"))
    assert not is_transient(OverviewError("BadRequestError"))
    assert not is_transient(OSError("cannot identify image file"))
