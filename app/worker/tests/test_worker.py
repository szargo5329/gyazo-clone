"""Worker tests: real Pillow processing, fake queue/storage backend."""

from __future__ import annotations

import base64
import io
import math
from types import SimpleNamespace

import pytest
from PIL import Image
from prometheus_client import REGISTRY, CollectorRegistry

from gyazo_worker.metrics import QueueDepthPoller, WorkerMetrics, start_metrics_server
from gyazo_worker.processor import THUMB_MAX_PX, InvalidImageError, ThumbnailProcessor
from gyazo_worker.worker import MAX_ATTEMPTS, AzureBackend, Job, handle, parse_message, run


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

    def update_record(self, image_id: str, fields: dict) -> None:
        self.records.setdefault(image_id, {}).update(fields)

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
    """Past MAX_ATTEMPTS with the table record gone: delete the job instead of looping."""
    from azure.core.exceptions import ResourceNotFoundError

    class GoneRecord(FakeBackend):
        def update_record(self, image_id, fields):
            raise ResourceNotFoundError("entity not found")

    backend = GoneRecord({})
    backend.fail_download = True
    job = Job("abc", MAX_ATTEMPTS, raw=None)
    assert handle(job, backend, ThumbnailProcessor()) == "failed"
    assert backend.deleted == [job]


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
    for result in ("ok", "error", "invalid", "poison", "malformed"):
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
