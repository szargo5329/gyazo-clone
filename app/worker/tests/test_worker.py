"""Worker tests: real Pillow processing, fake queue/storage backend."""

from __future__ import annotations

import base64
import io
import json
import math
from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from PIL import Image
from prometheus_client import REGISTRY, CollectorRegistry

from gyazo_worker import tracing
from gyazo_worker.metrics import QueueDepthPoller, WorkerMetrics, start_metrics_server
from gyazo_worker.processor import THUMB_MAX_PX, InvalidImageError, ThumbnailProcessor
from gyazo_worker.worker import (
    MAX_ATTEMPTS,
    AzureBackend,
    ImageDeletedError,
    Job,
    PeakHold,
    decode_message,
    handle,
    parse_message,
    run,
    trace_carrier,
)


def image_bytes(fmt: str, size=(800, 400), mode="RGB", frames: int = 1) -> bytes:
    out = io.BytesIO()
    imgs = [Image.new(mode, size, color=i * 40) for i in range(frames)]
    if frames > 1:
        imgs[0].save(out, format=fmt, save_all=True, append_images=imgs[1:])
    else:
        imgs[0].save(out, format=fmt)
    return out.getvalue()


class FakeBackend:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs
        self.records: dict[str, dict] = {}
        self.deleted: list[Job] = []
        self.fail_download = False
        self.gone: set[str] = set()  # images deleted by the owner
        self.sent: list[tuple[str, int, int]] = []  # overview retries: (id, attempt, delay)
        self.fail_enqueue = False

    def receive(self, max_messages: int) -> list[Job]:
        return []

    def delete(self, job: Job) -> None:
        self.deleted.append(job)

    def download(self, name: str) -> bytes:
        if self.fail_download:
            raise ConnectionError("storage blip")
        return self.blobs[name]

    def upload_thumbnail(self, name: str, data: bytes) -> None:
        self.blobs[name] = data

    def check_live(self, image_id: str) -> None:
        if image_id in self.gone:
            raise ImageDeletedError

    def delete_thumbnail(self, name: str) -> None:
        self.blobs.pop(name, None)

    def update_record(self, image_id: str, fields: dict) -> None:
        self.check_live(image_id)
        self.records.setdefault(image_id, {}).update(fields)

    def enqueue_overview_retry(self, image_id: str, attempt: int, delay: int) -> None:
        if self.fail_enqueue:
            raise ConnectionError("queue blip")
        self.sent.append((image_id, attempt, delay))

    def queue_depth(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("fmt", "mode", "frames"),
    [
        ("PNG", "RGB", 1),
        ("PNG", "RGBA", 1),
        ("JPEG", "RGB", 1),
        ("GIF", "P", 3),
        ("WEBP", "RGB", 1),
    ],
)
def test_processor_makes_bounded_webp_thumbnail(fmt, mode, frames):
    result = ThumbnailProcessor().process(image_bytes(fmt, mode=mode, frames=frames))
    assert (result.width, result.height, result.format) == (800, 400, fmt)
    with Image.open(io.BytesIO(result.thumbnail)) as thumb:
        assert thumb.format == "WEBP"
        assert max(thumb.size) <= THUMB_MAX_PX
        assert thumb.size == (320, 160)  # aspect ratio kept


@pytest.mark.parametrize("data", [b"", b"not an image", b"\x89PNG\r\n\x1a\n" + b"\x00" * 50])
def test_processor_rejects_garbage(data):
    with pytest.raises(InvalidImageError):
        ThumbnailProcessor().process(data)


@pytest.mark.parametrize("size", [(10_000, 10_000), (8_000, 7_500)])  # 100 MP and 60 MP
def test_processor_rejects_decompression_bomb(size):
    # Tiny file, huge declared dimensions: refused from the header, before decoding.
    # 60 MP sits in Pillow's warn-only band (40-80 MP), so this proves our own hard cap.
    bomb = image_bytes("PNG", size=size, mode="1")
    with pytest.raises(InvalidImageError):
        ThumbnailProcessor().process(bomb)


def test_handle_success_writes_thumb_and_marks_ready():
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    job = Job("abc", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "done"
    assert "thumb/abc.webp" in backend.blobs
    rec = backend.records["abc"]
    assert rec["status"] == "ready" and (rec["width"], rec["height"]) == (800, 400)
    assert rec["thumb_blob"] == "thumb/abc.webp"
    assert backend.deleted == [job]


def test_handle_is_idempotent_on_redelivery():
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    for _ in range(2):
        assert handle(Job("abc", 1, raw=None), backend, ThumbnailProcessor()) == "done"
    assert backend.records["abc"]["status"] == "ready"


def test_handle_invalid_image_fails_fast_without_retry():
    backend = FakeBackend({"img/bad": b"garbage"})
    job = Job("bad", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "failed"
    assert backend.records["bad"]["status"] == "failed"
    assert backend.deleted == [job]


def test_handle_transient_error_leaves_job_for_retry():
    backend = FakeBackend({})
    backend.fail_download = True
    job = Job("abc", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "retry"
    assert backend.deleted == [] and "abc" not in backend.records


def test_handle_poison_message_gives_up_after_max_attempts():
    backend = FakeBackend({})
    backend.fail_download = True
    job = Job("abc", MAX_ATTEMPTS, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "failed"
    assert backend.records["abc"]["status"] == "failed"
    assert backend.deleted == [job]


VALID_ID = "A1b2C3d4E5f6G7h8I9j0Kl"


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b64(f'{{"id": "{VALID_ID}"}}'), VALID_ID),
        (b64('{"id": "abc123"}'), None),  # wrong length
        (b64('{"id": "' + "é" * 22 + '"}'), None),  # non-ASCII letters
        (b64('{"id": "../x"}'), None),
        (b64('{"id": 5}'), None),
        (b64("{}"), None),
        (b64("[]"), None),
        (b64("not json"), None),
        ("%%% not base64 %%%", None),
        (f'{{"id": "{VALID_ID}"}}', None),  # plain JSON: wrong encoding, refused
    ],
)
def test_parse_message(content, expected):
    assert parse_message(content) == expected


class FailingAfterProcess(FakeBackend):
    def __init__(self, blobs, fail_on: str) -> None:
        super().__init__(blobs)
        self.fail_on = fail_on
        self.give_up_fails = False

    def upload_thumbnail(self, name, data):
        if self.fail_on == "upload":
            raise ConnectionError("blob write failed")
        super().upload_thumbnail(name, data)

    def update_record(self, image_id, fields):
        if self.fail_on == "update" or (self.give_up_fails and fields.get("status") == "failed"):
            raise ConnectionError("table write failed")
        super().update_record(image_id, fields)


@pytest.mark.parametrize("fail_on", ["upload", "update"])
def test_handle_errors_after_processing_retry_instead_of_crashing(fail_on):
    backend = FailingAfterProcess({"img/abc": image_bytes("PNG")}, fail_on)
    job = Job("abc", 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "retry"  # no exception escapes
    assert backend.deleted == []


def test_handle_errors_after_processing_give_up_at_max_attempts():
    backend = FailingAfterProcess({"img/abc": image_bytes("PNG")}, "upload")
    job = Job("abc", MAX_ATTEMPTS, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "failed"
    assert backend.records["abc"]["status"] == "failed" and backend.deleted == [job]


def test_handle_never_raises_even_if_marking_failed_fails():
    backend = FailingAfterProcess({"img/abc": image_bytes("PNG")}, "upload")
    backend.give_up_fails = True
    assert handle(Job("abc", MAX_ATTEMPTS, raw=None), backend, ThumbnailProcessor()) == "retry"


def test_handle_drops_job_that_exceeded_attempts_before_any_work():
    """A job that crashes the process (e.g. OOM) never raises in Python, but its
    dequeue count climbs: it must be retired without touching the image again."""
    backend = FakeBackend({})  # download would KeyError if called
    job = Job("abc", MAX_ATTEMPTS + 1, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "failed"
    assert backend.records["abc"] == {"status": "failed", "error": "too many attempts"}
    assert backend.deleted == [job]


def test_worker_queue_client_keeps_encoding_and_parses_api_messages(monkeypatch):
    """Regression twin of the API test: the worker's client must carry the same policy,
    and what the API's policy produces must parse here."""
    from azure.storage.queue import TextBase64EncodePolicy

    from gyazo_worker.worker import AzureBackend

    monkeypatch.setenv("STORAGE_AUTH_MODE", "key")
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "devstoreaccount1")
    monkeypatch.setenv("STORAGE_ACCOUNT_KEY", "dGVzdA==")
    monkeypatch.setenv("STORAGE_QUEUE_ENDPOINT", "http://azurite:10001/devstoreaccount1")
    backend = AzureBackend()
    assert isinstance(backend._queue._message_encode_policy, TextBase64EncodePolicy)
    producer = TextBase64EncodePolicy()
    producer.configure(require_encryption=False, key_encryption_key=None, resolver=None)
    assert parse_message(producer(f'{{"id": "{VALID_ID}"}}')) == VALID_ID


def test_handle_drops_job_whose_record_was_deleted():
    """Never downloaded again; a thumbnail left by an earlier attempt is removed."""
    for attempt in (1, MAX_ATTEMPTS, MAX_ATTEMPTS + 1):
        backend = FakeBackend({"thumb/abc.webp": b"left over"})
        backend.fail_download = True
        backend.gone = {"abc"}
        job = Job("abc", attempt, raw=None)
        assert handle(job, backend, ThumbnailProcessor()) == "dropped"
        assert backend.deleted == [job]
        assert backend.blobs == {} and backend.records == {}


def test_handle_keeps_the_job_if_cleanup_after_a_delete_fails(caplog):
    class Backend(FakeBackend):
        def delete_thumbnail(self, name):
            raise ConnectionError(f"url: /images/{name}")

    backend = Backend({})
    backend.gone = {VALID_ID}
    assert handle(Job(VALID_ID, 1, raw=None), backend, ThumbnailProcessor()) == "retry"
    assert backend.deleted == [] and VALID_ID not in caplog.text


def test_missing_table_is_an_outage_not_a_deleted_image():
    from azure.core.exceptions import ResourceNotFoundError

    class Table:
        code = "TableNotFound"

        def get_entity(self, *args):
            error = ResourceNotFoundError("not found")
            error.error_code = self.code
            raise error

    backend = AzureBackend.__new__(AzureBackend)
    backend._table = Table()
    with pytest.raises(ResourceNotFoundError):
        backend.check_live("abc")
    backend._table.code = "ResourceNotFound"
    with pytest.raises(ImageDeletedError):
        backend.check_live("abc")


# --- metrics ---------------------------------------------------------------------
# Each test gets its own registry, so counts never leak between tests.


@pytest.fixture
def metrics() -> tuple[WorkerMetrics, CollectorRegistry]:
    registry = CollectorRegistry()
    return WorkerMetrics(registry), registry


def jobs(registry: CollectorRegistry, result: str) -> float | None:
    return registry.get_sample_value("worker_jobs_total", {"result": result})


def test_metrics_all_results_start_at_zero(metrics):
    _, registry = metrics
    for result in ("ok", "error", "invalid", "poison", "deleted", "malformed"):
        assert jobs(registry, result) == 0
    assert math.isnan(registry.get_sample_value("worker_queue_depth"))


def test_metrics_ok_job_counted_and_timed(metrics):
    m, registry = metrics
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    assert handle(Job("abc", 1, raw=None), backend, ThumbnailProcessor(), m) == "done"
    assert jobs(registry, "ok") == 1
    assert registry.get_sample_value("worker_job_duration_seconds_count") == 1
    assert registry.get_sample_value("worker_job_duration_seconds_sum") > 0


@pytest.mark.parametrize(
    ("blobs", "fail_download", "dequeue_count", "result"),
    [
        ({}, True, 1, "error"),  # transient: left for retry
        ({"img/abc": b"garbage"}, False, 1, "invalid"),
        ({}, True, MAX_ATTEMPTS, "poison"),  # gave up after repeated errors
        ({}, False, MAX_ATTEMPTS + 1, "poison"),  # retired before any work
    ],
)
def test_metrics_failure_results(metrics, blobs, fail_download, dequeue_count, result):
    m, registry = metrics
    backend = FakeBackend(blobs)
    backend.fail_download = fail_download
    handle(Job("abc", dequeue_count, raw=None), backend, ThumbnailProcessor(), m)
    assert jobs(registry, result) == 1
    assert jobs(registry, "ok") == 0
    assert registry.get_sample_value("worker_job_duration_seconds_count") == 1


def test_metrics_labels_never_carry_job_data(metrics):
    m, registry = metrics
    backend = FakeBackend({"img/" + VALID_ID: image_bytes("PNG")})
    handle(Job(VALID_ID, 1, raw=None), backend, ThumbnailProcessor(), m)
    values = {v for metric in registry.collect() for s in metric.samples for v in s.labels.values()}
    assert not any(VALID_ID in v for v in values)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_queue_depth_poller_sets_gauge_once_per_interval(metrics):
    m, registry = metrics
    calls = []

    def read() -> int:
        calls.append(1)
        return 7

    clock = FakeClock()
    poller = QueueDepthPoller(read, m, interval=15, clock=clock)
    poller.maybe_refresh()
    poller.maybe_refresh()  # same instant: no second storage call
    assert registry.get_sample_value("worker_queue_depth") == 7 and len(calls) == 1
    clock.now += 15
    poller.maybe_refresh()
    assert len(calls) == 2


def test_queue_depth_failure_sets_nan_and_does_not_raise(metrics, caplog):
    m, registry = metrics
    depth = iter([3])

    def read() -> int:
        try:
            return next(depth)
        except StopIteration:
            raise PermissionError("403 AuthorizationPermissionMismatch") from None

    clock = FakeClock()
    poller = QueueDepthPoller(read, m, interval=15, clock=clock)
    poller.maybe_refresh()
    assert registry.get_sample_value("worker_queue_depth") == 3
    for _ in range(3):
        clock.now += 15
        poller.maybe_refresh()  # must not raise
    assert math.isnan(registry.get_sample_value("worker_queue_depth"))
    failures = [r for r in caplog.records if "queue depth read failed" in r.getMessage()]
    assert len(failures) == 1  # logged on the transition, not every interval


def test_run_survives_queue_depth_failure_and_counts_jobs(metrics):
    m, registry = metrics

    class Backend(FakeBackend):
        def queue_depth(self) -> int:
            raise ConnectionError("queue endpoint down")

        def receive(self, max_messages: int) -> list[Job]:
            return [Job("abc", 1, raw=None)]

    stopper = SimpleNamespace(stopped=False)

    def delete(job: Job) -> None:
        stopper.stopped = True  # stop after the first job

    backend = Backend({"img/abc": image_bytes("PNG")})
    backend.delete = delete
    run(backend, ThumbnailProcessor(), stopper, idle_sleep=0, metrics=m)
    assert jobs(registry, "ok") == 1
    assert math.isnan(registry.get_sample_value("worker_queue_depth"))


def test_malformed_messages_are_counted_on_the_injected_metrics(metrics):
    m, registry = metrics

    class Queue:
        def __init__(self) -> None:
            self.deleted = []

        def receive_messages(self, **kwargs):
            return [SimpleNamespace(id="m1", content="not base64 json", dequeue_count=1)]

        def delete_message(self, msg) -> None:
            self.deleted.append(msg)

    backend = AzureBackend.__new__(AzureBackend)  # skip __init__: no Azure clients
    backend._queue = Queue()
    backend._visibility = 60
    backend._metrics = m
    before_global = REGISTRY.get_sample_value("worker_jobs_total", {"result": "malformed"})
    assert backend.receive(8) == []
    assert jobs(registry, "malformed") == 1
    # Nothing leaks into the process-wide registry.
    assert REGISTRY.get_sample_value("worker_jobs_total", {"result": "malformed"}) == before_global
    assert len(backend._queue.deleted) == 1


def test_azure_backend_uses_injected_metrics(monkeypatch, metrics):
    m, _ = metrics
    monkeypatch.setenv("STORAGE_AUTH_MODE", "key")
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "devstoreaccount1")
    monkeypatch.setenv("STORAGE_ACCOUNT_KEY", "dGVzdA==")
    assert AzureBackend(m)._metrics is m


def test_queue_depth_call_is_bounded():
    """Runs on the job loop: must carry server and client timeouts and no retries."""
    calls = []

    class Queue:
        def get_queue_properties(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(approximate_message_count=4)

    backend = AzureBackend.__new__(AzureBackend)
    backend._queue = Queue()
    assert backend.queue_depth() == 4
    assert calls == [{"timeout": 5, "connection_timeout": 5, "read_timeout": 5, "retry_total": 0}]


def test_metrics_server_disabled_when_port_is_zero(monkeypatch):
    def must_not_bind(*args, **kwargs):
        raise AssertionError("bound a port")

    monkeypatch.setattr("gyazo_worker.metrics._start_http_server", must_not_bind)
    start_metrics_server(0)


def test_max_dequeue_count_gauge_holds_the_peak_across_polls(metrics):
    m, registry = metrics
    assert registry.get_sample_value("worker_max_dequeue_count") == 0
    seen: list[float | None] = []
    polls = iter([[Job("a", 1, raw=None), Job("b", 3, raw=None), Job("c", 2, raw=None)], []])
    stopper = SimpleNamespace(stopped=False)

    class Backend(FakeBackend):
        def receive(self, max_messages: int) -> list[Job]:
            seen.append(registry.get_sample_value("worker_max_dequeue_count"))
            batch = next(polls, None)
            if batch is None:
                stopper.stopped = True
                return []
            return batch

    blobs = {f"img/{i}": image_bytes("PNG", size=(8, 8)) for i in "abc"}
    run(Backend(blobs), ThumbnailProcessor(), stopper, idle_sleep=0, metrics=m)
    assert seen == [0, 3, 3]  # before any poll, after the batch, held through the empty poll


def test_peak_hold_drops_only_after_the_hold_window():
    now = [0.0]
    values: list[float] = []
    hold = PeakHold(values.append, hold=90, clock=lambda: now[0])
    hold.observe(3)
    now[0] = 2
    hold.observe(0)  # retried job invisible: still held
    now[0] = 60
    hold.observe(4)  # it came back: new peak
    now[0] = 149
    hold.observe(0)
    now[0] = 150
    hold.observe(0)  # 90s since the last peak: drops
    assert values == [3, 4, 0]


def test_max_dequeue_count_keeps_value_when_receive_fails(metrics, monkeypatch):
    m, registry = metrics
    m.max_dequeue_count.set(4)
    stopper = SimpleNamespace(stopped=False)

    class Backend(FakeBackend):
        def receive(self, max_messages: int) -> list[Job]:
            stopper.stopped = True
            raise ConnectionError("queue down")

    monkeypatch.setattr("gyazo_worker.worker.time.sleep", lambda s: None)
    run(Backend({}), ThumbnailProcessor(), stopper, idle_sleep=0, metrics=m)
    assert registry.get_sample_value("worker_max_dequeue_count") == 4


# --- tracing (D-039) -------------------------------------------------------------
# One SDK tracer provider per process (OTel allows setting the global once); each test
# module adds its own in-memory exporter and clears it per test.

TRACE_ID = "ab" * 16  # low-entropy fakes
PARENT_SPAN_ID = "cd" * 8
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN_ID}-01"
_GLOBAL_SPANS = InMemorySpanExporter()
_global_installed = False


@pytest.fixture
def spans() -> InMemorySpanExporter:
    global _global_installed
    if not _global_installed:
        provider = trace.get_tracer_provider()
        if not isinstance(provider, TracerProvider):
            provider = TracerProvider()
            trace.set_tracer_provider(provider)
        provider.add_span_processor(tracing.HardeningSpanProcessor())  # as in production
        provider.add_span_processor(SimpleSpanProcessor(_GLOBAL_SPANS))
        _global_installed = True
    _GLOBAL_SPANS.clear()
    return _GLOBAL_SPANS


def process_span(spans: InMemorySpanExporter):
    (span,) = [s for s in spans.get_finished_spans() if s.name == "queue.process"]
    return span


def test_process_span_continues_the_producer_trace(spans, metrics):
    m, _ = metrics
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    job = Job("abc", 2, raw=None, message_id="msg-1", trace={"traceparent": TRACEPARENT})
    assert handle(job, backend, ThumbnailProcessor(), m) == "done"
    span = process_span(spans)
    assert span.kind == SpanKind.CONSUMER
    assert span.parent.trace_id == int(TRACE_ID, 16)
    assert span.parent.span_id == int(PARENT_SPAN_ID, 16)
    assert span.parent.is_remote
    assert span.context.trace_id == int(TRACE_ID, 16)  # same trace as the api request
    (link,) = span.links
    assert (link.context.trace_id, link.context.span_id) == (
        int(TRACE_ID, 16),
        int(PARENT_SPAN_ID, 16),
    )
    assert dict(span.attributes) == {
        "messaging.system": "azure_storage_queue",
        "messaging.operation.type": "process",
        "messaging.azure_storage_queue.message.dequeue_count": 2,
        "messaging.message.id": "msg-1",
        "gyazo.job.result": "ok",
    }
    assert span.status.status_code == StatusCode.UNSET
    assert "abc" not in json.dumps(dict(span.attributes))


@pytest.mark.parametrize(
    "carrier",
    [
        {},
        {"traceparent": "garbage"},
        {"traceparent": "00-" + "0" * 32 + "-" + "0" * 16 + "-01"},  # invalid all-zero IDs
        {"tracestate": "k=v"},
    ],
)
def test_missing_or_bad_carrier_still_processes_as_a_new_trace(spans, metrics, carrier):
    m, _ = metrics
    backend = FakeBackend({"img/abc": image_bytes("PNG")})
    job = Job("abc", 1, raw=None, trace=carrier)
    assert handle(job, backend, ThumbnailProcessor(), m) == "done"
    span = process_span(spans)
    assert span.parent is None and span.links == ()
    assert "messaging.message.id" not in span.attributes


def test_process_span_records_failure_and_keeps_retry_behaviour(spans, metrics):
    m, _ = metrics
    backend = FakeBackend({})
    backend.fail_download = True
    job = Job("abc", 1, raw=None, trace={"traceparent": TRACEPARENT})
    assert handle(job, backend, ThumbnailProcessor(), m) == "retry"
    assert backend.deleted == []  # unchanged: left for the visibility timeout
    span = process_span(spans)
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["gyazo.job.result"] == "error"
    (event,) = [e for e in span.events if e.name == "exception"]
    assert event.attributes["exception.type"] == "ConnectionError"


def test_deleted_image_is_counted_and_not_an_error(spans, metrics):
    m, registry = metrics
    backend = FakeBackend({})
    backend.gone = {"abc"}
    handle(Job("abc", 1, raw=None), backend, ThumbnailProcessor(), m)
    assert jobs(registry, "deleted") == 1
    assert process_span(spans).status.status_code == StatusCode.UNSET


def test_poison_job_span_is_an_error(spans, metrics):
    m, _ = metrics
    job = Job("abc", MAX_ATTEMPTS + 1, raw=None)
    assert handle(job, FakeBackend({}), ThumbnailProcessor(), m) == "failed"
    span = process_span(spans)
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["gyazo.job.result"] == "poison"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (None, {}),
        ({"id": VALID_ID}, {}),  # pre-tracing message
        ({"id": VALID_ID, "trace": "00-abc"}, {}),
        ({"id": VALID_ID, "trace": ["traceparent"]}, {}),
        ({"id": VALID_ID, "trace": {"traceparent": 5}}, {}),
        ({"id": VALID_ID, "trace": {"traceparent": ""}}, {}),
        ({"id": VALID_ID, "trace": {"traceparent": "x" * 129}}, {}),
        ({"id": VALID_ID, "trace": {"traceparent": TRACEPARENT}}, {"traceparent": TRACEPARENT}),
        (
            {"id": VALID_ID, "trace": {"traceparent": TRACEPARENT, "tracestate": "k=v"}},
            {"traceparent": TRACEPARENT, "tracestate": "k=v"},
        ),
        (  # baggage and unknown keys are never passed to the propagator
            {"id": VALID_ID, "trace": {"traceparent": TRACEPARENT, "baggage": "k=v", "x": "y"}},
            {"traceparent": TRACEPARENT},
        ),
        ({"id": VALID_ID, "trace": {"tracestate": "k=" + "v" * 600}}, {}),
    ],
)
def test_trace_carrier_is_validated(body, expected):
    assert trace_carrier(body) == expected


def test_parse_message_accepts_messages_with_and_without_trace():
    with_trace = b64(json.dumps({"id": VALID_ID, "trace": {"traceparent": TRACEPARENT}}))
    assert parse_message(with_trace) == VALID_ID
    assert parse_message(b64(json.dumps({"id": VALID_ID, "trace": 7}))) == VALID_ID
    assert decode_message(b64("[1]")) is None


def test_receive_attaches_carrier_and_message_id(metrics):
    m, _ = metrics
    messages = [
        SimpleNamespace(
            id="m1",
            content=b64(json.dumps({"id": VALID_ID, "trace": {"traceparent": TRACEPARENT}})),
            dequeue_count=3,
        ),
        SimpleNamespace(id="m2", content=b64(json.dumps({"id": VALID_ID})), dequeue_count=1),
        SimpleNamespace(
            id="m3", content=b64(json.dumps({"id": VALID_ID, "trace": "junk"})), dequeue_count=1
        ),
    ]

    class Queue:
        def receive_messages(self, **kwargs):
            return messages

    backend = AzureBackend.__new__(AzureBackend)  # skip __init__: no Azure clients
    backend._queue = Queue()
    backend._visibility = 60
    backend._metrics = m
    jobs = backend.receive(8)
    assert [(j.message_id, j.dequeue_count, j.trace) for j in jobs] == [
        ("m1", 3, {"traceparent": TRACEPARENT}),
        ("m2", 1, {}),
        ("m3", 1, {}),
    ]


def test_tracing_is_a_noop_without_connection_string(monkeypatch):
    import azure.monitor.opentelemetry as distro

    def must_not_configure(**kwargs):
        raise AssertionError("configured Azure Monitor without a connection string")

    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.setattr(distro, "configure_azure_monitor", must_not_configure)
    assert tracing.configure_tracing() is False


def test_tracing_configures_entra_auth_and_no_auto_instrumentation(monkeypatch):
    import azure.monitor.opentelemetry as distro
    from azure.identity import ManagedIdentityCredential

    calls: list[dict] = []
    monkeypatch.setattr(distro, "configure_azure_monitor", lambda **kw: calls.append(kw))
    monkeypatch.setenv(
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    )
    monkeypatch.setenv("AZURE_CLIENT_ID", "00000000-0000-0000-0000-000000000001")
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    assert tracing.configure_tracing() is True
    (kw,) = calls
    assert isinstance(kw["credential"], ManagedIdentityCredential)
    assert kw["resource"].attributes["service.name"] == "gyazo-worker"
    assert all(o == {"enabled": False} for o in kw["instrumentation_options"].values())
    assert "azure_sdk" in kw["instrumentation_options"]
    assert kw["disable_logging"] and kw["disable_metrics"] and kw["disable_offline_storage"]


def test_exception_text_never_reaches_spans(spans, metrics):
    """azure-core transport errors quote the request URL (the image ID) in their message."""
    from azure.core.exceptions import ServiceRequestError

    m, _ = metrics
    image_id = "A1b2C3d4E5f6G7h8I9j0Kl"

    class Backend(FakeBackend):
        def download(self, name: str) -> bytes:
            raise ServiceRequestError(f"Max retries exceeded with url: /images/{name}")

    assert handle(Job(image_id, 1, raw=None), Backend({}), ThumbnailProcessor(), m) == "retry"
    span = process_span(spans)
    (event,) = [e for e in span.events if e.name == "exception"]
    assert dict(event.attributes)["exception.type"] == "ServiceRequestError"
    for s in spans.get_finished_spans():
        dump = json.dumps(
            {"status": s.status.description, "events": [dict(e.attributes) for e in s.events]},
            default=str,
        )
        assert image_id not in dump and "Max retries" not in dump, dump
    assert span.status.description == "error"


def test_decode_message_drops_deeply_nested_json():
    deep = "[" * 100_000 + "]" * 100_000
    assert decode_message(base64.b64encode(deep.encode()).decode()) is None


def test_run_holds_the_dequeue_peak_longer_than_the_visibility_timeout(metrics, monkeypatch):
    m, _ = metrics
    holds: list[float] = []

    class RecordingHold(PeakHold):
        def __init__(self, setter, hold: float = 90.0, **kwargs) -> None:
            holds.append(hold)
            super().__init__(setter, hold=hold, **kwargs)

    monkeypatch.setenv("JOB_VISIBILITY_TIMEOUT", "120")
    monkeypatch.setattr("gyazo_worker.worker.PeakHold", RecordingHold)
    stopper = SimpleNamespace(stopped=False)

    class Backend(FakeBackend):
        def receive(self, max_messages: int) -> list[Job]:
            stopper.stopped = True
            return []

    run(Backend({}), ThumbnailProcessor(), stopper, idle_sleep=0, metrics=m)
    assert holds == [150]


@pytest.fixture
def distro_calls(monkeypatch) -> list[dict]:
    import azure.monitor.opentelemetry as distro

    calls: list[dict] = []
    monkeypatch.setattr(distro, "configure_azure_monitor", lambda **kw: calls.append(kw))
    monkeypatch.setenv(
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    )
    for var in tracing.EXPORTERS_FORCED_OFF:  # configure_tracing writes these; keep tests hermetic
        monkeypatch.delenv(var, raising=False)
    return calls


def test_tracing_really_disables_distro_logs_and_metrics(monkeypatch, distro_calls):
    """The distro ignores disable_logging/disable_metrics kwargs and reads the env instead:
    run its real configuration step on what configure_tracing passed."""
    from azure.monitor.opentelemetry._constants import (
        DISABLE_LOGGING_ARG,
        DISABLE_METRICS_ARG,
        DISABLE_TRACING_ARG,
    )
    from azure.monitor.opentelemetry._utils.configurations import _get_configurations

    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "console")  # a deployment asking for logs
    monkeypatch.delenv("OTEL_METRICS_EXPORTER", raising=False)
    assert tracing.configure_tracing() is True
    effective = _get_configurations(**distro_calls[0])
    assert effective[DISABLE_LOGGING_ARG] is True
    assert effective[DISABLE_METRICS_ARG] is True
    assert effective[DISABLE_TRACING_ARG] is False
