"""Queue worker loop: receive job → process → write thumbnail + metadata → delete job.

Delivery is at-least-once, so handling is idempotent (thumbnail overwrite, entity merge).
Failures:
- invalid image          → mark ``failed`` and delete the job (retrying can't help)
- transient error        → leave the job; it reappears after the visibility timeout
- dequeued MAX_ATTEMPTS+ → poison: mark ``failed`` and delete, so one bad job can't loop forever

AI overview retries: a transient overview failure (model 429/5xx/timeout, network or token
error) doesn't mark the overview failed. The job sends a new, overview-only message
{"id", "overview_attempt": n} that stays invisible for OVERVIEW_RETRY_DELAYS[n], and the
overview stays "pending". That message never touches the thumbnail. At most
MAX_OVERVIEW_ATTEMPTS attempts per image; after the last one, or on a permanent failure
(content filter, unreadable answer), the overview is marked failed.

The owner can delete an image at any moment (D-048). Every record write therefore refuses a
record that is gone or "deleting" (ImageDeletedError), and the job then removes what it may
have written after the delete passed by: the thumbnail and the cached overview.

Tracing (D-039): each job runs in a "queue.process" span parented on the api's
"queue.publish" span via the W3C context in the message body (see tracing.py).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from azure.core import MatchConditions
from azure.core.exceptions import ResourceModifiedError, ResourceNotFoundError
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode

from .metrics import QueueDepthPoller, WorkerMetrics, start_metrics_server
from .processor import InvalidImageError, Processor, ThumbnailProcessor

if TYPE_CHECKING:
    from .overview import OverviewStep
from .tracing import configure_tracing

log = logging.getLogger("gyazo_worker")

MAX_ATTEMPTS = 5
QUEUE_DEPTH_TIMEOUT = 5  # seconds, per Get Queue Metadata call (it runs on the job loop)
PARTITION_ROW = "meta"
DELETING = "deleting"  # must match the API (gyazo_api.storage)
CONFLICT_ATTEMPTS = 5  # re-reads when another writer changed the record in between
# Overview attempts per image (the first in the upload's job, then overview-only retries).
# Each attempt is one OverviewStep run: at most overview.ATTEMPTS model calls.
MAX_OVERVIEW_ATTEMPTS = 3
# Seconds the retry message for attempt n stays invisible: growing, so a long outage
# costs at most two extra attempts per image, about 12 minutes apart from the first.
OVERVIEW_RETRY_DELAYS = {2: 120, 3: 600}

# Spans carry fixed names and attributes only: never image IDs, blob names or URLs.
_tracer = trace.get_tracer("gyazo_worker")
# Trace carrier limits: only W3C keys (no baggage), each value bounded. traceparent is
# 55 chars in version 00; 128 leaves room for future versions. tracestate's own limit is 512.
TRACE_VALUE_LIMITS = {"traceparent": 128, "tracestate": 512}

_default_metrics: WorkerMetrics | None = None


def default_metrics() -> WorkerMetrics:
    # Created once per process: the global registry rejects duplicate metric names.
    global _default_metrics
    if _default_metrics is None:
        _default_metrics = WorkerMetrics()
    return _default_metrics


def blob_name(image_id: str) -> str:  # must match the API's layout (gyazo_api.images)
    return f"img/{image_id}"


def thumb_blob_name(image_id: str) -> str:
    return f"thumb/{image_id}.webp"


class ImageDeletedError(Exception):
    """The image's record is gone or being deleted. Carries no ID."""


@dataclass
class Job:
    image_id: str
    dequeue_count: int
    raw: Any  # the SDK message, needed to delete it
    message_id: str | None = None  # the queue's message GUID, for the span
    trace: dict[str, str] = field(default_factory=dict)  # validated W3C carrier, or {}
    # None: the upload's job (thumbnail, then overview). 2..MAX_OVERVIEW_ATTEMPTS: an
    # overview-only retry message.
    overview_attempt: int | None = None


class Backend(Protocol):
    def receive(self, max_messages: int) -> list[Job]: ...
    def delete(self, job: Job) -> None: ...
    def download(self, name: str) -> bytes: ...
    def upload_thumbnail(self, name: str, data: bytes) -> None: ...
    def check_live(self, image_id: str) -> None: ...  # raises ImageDeletedError
    def update_record(self, image_id: str, fields: dict[str, Any]) -> None: ...  # same
    def delete_thumbnail(self, name: str) -> None: ...
    def delete_cached_overview(self, digest: str) -> None: ...
    def enqueue_overview_retry(self, image_id: str, attempt: int, delay: int) -> None: ...
    def queue_depth(self) -> int: ...


def _give_up(job: Job, backend: Backend, error: str) -> str:
    backend.update_record(job.image_id, {"status": "failed", "error": error})
    backend.delete(job)
    return "failed"


def _give_up_overview(job: Job, backend: Backend) -> str:
    """Poison overview-only retry: mark only the overview failed, never the image."""
    backend.update_record(job.image_id, {"overview_status": "failed"})
    backend.delete(job)
    return "failed"


def _drop_deleted(job: Job, backend: Backend, overview_key: str | None) -> tuple[str, str]:
    """The image was deleted: remove what this job may have written since, then the job."""
    try:
        backend.delete_thumbnail(thumb_blob_name(job.image_id))
        if overview_key:
            backend.delete_cached_overview(overview_key)
        backend.delete(job)
    except Exception as e:
        log.warning("cleanup after a delete failed, will retry: %s", type(e).__name__)
        return "retry", "error"
    log.info("image was deleted; dropped its job")
    return "dropped", "deleted"


def handle(
    job: Job,
    backend: Backend,
    processor: Processor,
    metrics: WorkerMetrics | None = None,
    overview: OverviewStep | None = None,
) -> str:
    """Process one job. Returns the outcome for logs/tests: done | failed | dropped | retry.

    Never raises: any error either retries (job reappears after the visibility timeout)
    or, past MAX_ATTEMPTS, marks the image failed. A crash here would kill the worker.
    """
    m = metrics or default_metrics()
    start = time.perf_counter()
    with _process_span(job) as span:
        if job.overview_attempt is None:
            outcome, result = _handle(job, backend, processor, overview, m)
        else:
            outcome, result = _handle_overview_retry(job, backend, overview, m)
        span.set_attribute("gyazo.job.result", result)  # fixed set (metrics.RESULTS)
        if result not in ("ok", "deleted"):
            span.set_status(Status(StatusCode.ERROR, result))
    m.jobs.labels(result).inc()
    m.duration.observe(time.perf_counter() - start)
    return outcome


def _handle(
    job: Job,
    backend: Backend,
    processor: Processor,
    overview: OverviewStep | None = None,
    metrics: WorkerMetrics | None = None,
) -> tuple[str, str]:
    """handle() without metrics: returns (outcome, metrics result label)."""
    image_id = job.image_id
    overview_key: str | None = None
    try:
        # Checked before any work: a job that keeps killing the process (e.g. OOM)
        # never reaches an except block, but its dequeue count still climbs.
        if job.dequeue_count > MAX_ATTEMPTS:
            log.error("poison job id=%s dequeued %d times", image_id, job.dequeue_count)
            return _give_up(job, backend, "too many attempts"), "poison"
        # A redelivered job may have left a thumbnail behind, and a deleted image must not
        # be sent to the model.
        backend.check_live(image_id)
        try:
            data = backend.download(blob_name(image_id))
            result = processor.process(data)
        except InvalidImageError as e:
            trace.get_current_span().record_exception(e)
            log.warning("invalid image id=%s: %s", image_id, e)
            return _give_up(job, backend, "invalid image"), "invalid"
        if overview is not None:
            overview_key = overview.key(data)
        backend.upload_thumbnail(thumb_blob_name(image_id), result.thumbnail)
        backend.update_record(
            image_id,
            {
                "status": "ready",
                "width": result.width,
                "height": result.height,
                "format": result.format,
                "thumb_blob": thumb_blob_name(image_id),
                # The key is stored before the cache row can exist, so a delete finds it.
                **(
                    {"overview_status": "pending", "overview_key": overview_key}
                    if overview_key
                    else {}
                ),
            },
        )
        if overview is not None:
            # After the thumbnail is safe: a model failure only marks the overview failed
            # or schedules a retry (attempt() never raises), and a crash here redelivers
            # the job, where the cache avoids paying twice for a call that already finished.
            _overview_attempt(job, backend, overview, data, 1, metrics or default_metrics())
        backend.delete(job)
    except ImageDeletedError:
        return _drop_deleted(job, backend, overview_key)
    except Exception as e:
        trace.get_current_span().record_exception(e)
        if job.dequeue_count >= MAX_ATTEMPTS:
            log.exception("giving up id=%s after %d attempts", image_id, job.dequeue_count)
            try:
                return _give_up(job, backend, "processing error"), "poison"
            except ImageDeletedError:
                return _drop_deleted(job, backend, overview_key)
            except Exception:
                log.exception("could not mark id=%s failed; it will be retried", image_id)
                return "retry", "error"
        log.exception("transient failure id=%s attempt=%d", image_id, job.dequeue_count)
        return "retry", "error"
    log.info("processed id=%s %dx%d", image_id, result.width, result.height)
    return "done", "ok"


def _overview_attempt(
    job: Job,
    backend: Backend,
    overview: OverviewStep,
    data: bytes,
    attempt: int,
    metrics: WorkerMetrics,
) -> None:
    """Run overview attempt ``attempt`` and record it: ready, failed, or a retry scheduled.

    Raises ImageDeletedError if the record went away meanwhile (the caller cleans up).
    """
    result = overview.attempt(data)
    if result.status == "ready":
        backend.update_record(job.image_id, {"overview_status": "ready", "overview": result.text})
        return
    if result.transient and attempt < MAX_OVERVIEW_ATTEMPTS:
        nxt = attempt + 1
        try:
            backend.enqueue_overview_retry(job.image_id, nxt, OVERVIEW_RETRY_DELAYS[nxt])
        except Exception as e:
            # Not retried through the visibility timeout: that would call the model again.
            log.warning("could not schedule an overview retry: %s", type(e).__name__)
        else:
            metrics.overview_retries.labels("scheduled").inc()
            log.info("overview retry %d scheduled in %ds", nxt, OVERVIEW_RETRY_DELAYS[nxt])
            return  # overview_status stays "pending"
    if result.transient:
        metrics.overview_retries.labels("gave_up").inc()
    backend.update_record(job.image_id, {"overview_status": "failed"})


def _handle_overview_retry(
    job: Job, backend: Backend, overview: OverviewStep | None, metrics: WorkerMetrics
) -> tuple[str, str]:
    """An overview-only retry message: never touches the thumbnail or the image status."""
    image_id = job.image_id
    attempt = job.overview_attempt
    overview_key: str | None = None
    try:
        if attempt not in OVERVIEW_RETRY_DELAYS:  # receive() drops these; belt and braces
            log.warning("dropping overview retry with a bad attempt number")
            backend.delete(job)
            return "dropped", "malformed"
        if job.dequeue_count > MAX_ATTEMPTS:
            log.error("poison overview retry id=%s dequeued %d times", image_id, job.dequeue_count)
            return _give_up_overview(job, backend), "poison"
        # Deleted meanwhile (D-048): nothing is downloaded, sent or written back.
        backend.check_live(image_id)
        if overview is None:  # the AI overview was switched off since the retry was sent
            backend.update_record(image_id, {"overview_status": "failed"})
            backend.delete(job)
            return "done", "ok"
        data = backend.download(blob_name(image_id))
        overview_key = overview.key(data)
        _overview_attempt(job, backend, overview, data, attempt, metrics)
        backend.delete(job)
    except ImageDeletedError:
        return _drop_deleted(job, backend, overview_key)
    except Exception as e:
        trace.get_current_span().record_exception(e)
        if job.dequeue_count >= MAX_ATTEMPTS:
            log.exception("giving up overview retry id=%s", image_id)
            try:
                return _give_up_overview(job, backend), "poison"
            except ImageDeletedError:
                return _drop_deleted(job, backend, overview_key)
            except Exception:
                log.exception("could not mark the overview of id=%s failed", image_id)
                return "retry", "error"
        log.exception("transient failure in overview retry id=%s", image_id)
        return "retry", "error"
    log.info("overview retry %d handled id=%s", attempt, image_id)
    return "done", "ok"


def _parent_context(carrier: dict[str, str]) -> Context | None:
    """The producer's context from a validated carrier, or None (the span becomes a root).

    Never raises: a bad carrier must not fail the job.
    """
    if not carrier:
        return None
    try:
        ctx = propagate.extract(carrier)
    except Exception:
        log.warning("ignoring unreadable trace context")
        return None
    return ctx if trace.get_current_span(ctx).get_span_context().is_valid else None


@contextmanager
def _process_span(job: Job) -> Iterator[Span]:
    """CONSUMER span for one job: child of the api's publish span, and linked to it.

    The parent gives one tree in the App Insights transaction view; the link is what the
    OTel messaging conventions prescribe for the producer→consumer hop.
    """
    parent = _parent_context(job.trace)
    links = [Link(trace.get_current_span(parent).get_span_context())] if parent else []
    attributes: dict[str, Any] = {
        "messaging.system": "azure_storage_queue",
        "messaging.operation.type": "process",
        "messaging.azure_storage_queue.message.dequeue_count": int(job.dequeue_count),
    }
    if job.message_id:
        attributes["messaging.message.id"] = str(job.message_id)
    if job.overview_attempt is not None:
        attributes["gyazo.overview.attempt"] = int(job.overview_attempt)
    with _tracer.start_as_current_span(
        "queue.process",
        context=parent,  # None = no parent: a new trace
        kind=SpanKind.CONSUMER,
        links=links,
        attributes=attributes,
    ) as span:
        yield span


_ID = re.compile(r"^[0-9A-Za-z]{22}$")  # same shape as the API's image IDs


def decode_message(content: str) -> dict[str, Any] | None:
    """Decode a base64 JSON job object (D-020). Returns None for anything malformed.

    Decoding happens here, not in the SDK's decode policy, so one bad message can be
    dropped on its own instead of failing the whole receive batch.
    """
    try:
        body = json.loads(base64.b64decode(content, validate=True))
    except (ValueError, TypeError, binascii.Error, RecursionError):  # deep nesting
        return None
    return body if isinstance(body, dict) else None


def job_id(body: dict[str, Any] | None) -> str | None:
    image_id = body.get("id") if body else None
    return image_id if isinstance(image_id, str) and _ID.match(image_id) else None


def parse_message(content: str) -> str | None:
    """The image ID of a job {"id": ..., "trace"?: {...}}, or None if malformed."""
    return job_id(decode_message(content))


def overview_attempt(body: dict[str, Any] | None) -> tuple[bool, int | None]:
    """(valid, attempt) for the optional "overview_attempt" key of a job.

    Missing → (True, None): the upload's job. Anything but an int in 2..MAX_OVERVIEW_ATTEMPTS
    is invalid, so a forged or corrupted retry can't bypass the attempt limit.
    """
    if not body or "overview_attempt" not in body:
        return True, None
    value = body["overview_attempt"]
    if type(value) is int and value in OVERVIEW_RETRY_DELAYS:
        return True, value
    return False, None


def trace_carrier(body: dict[str, Any] | None) -> dict[str, str]:
    """The optional W3C carrier under "trace", validated; {} if missing or malformed.

    Older messages have no "trace" key; anything that isn't a dict of bounded strings
    is ignored rather than rejected, because tracing must never fail a job.
    """
    carrier = body.get("trace") if body else None
    if not isinstance(carrier, dict):
        return {}
    return {
        key: value
        for key, limit in TRACE_VALUE_LIMITS.items()
        if isinstance(value := carrier.get(key), str) and 0 < len(value) <= limit
    }


class AzureBackend:
    def __init__(self, metrics: WorkerMetrics | None = None) -> None:
        from azure.core.credentials import AzureNamedKeyCredential
        from azure.data.tables import TableServiceClient, UpdateMode
        from azure.storage.blob import BlobServiceClient
        from azure.storage.queue import QueueClient, TextBase64EncodePolicy

        self._metrics = metrics or default_metrics()  # same object run() records into
        env = os.environ
        account = env["STORAGE_ACCOUNT_NAME"]
        if env.get("STORAGE_AUTH_MODE", "entra") == "key":
            cred: Any = AzureNamedKeyCredential(account, env["STORAGE_ACCOUNT_KEY"])
        else:
            from azure.identity import DefaultAzureCredential

            cred = DefaultAzureCredential()
        blob_ep = env.get("STORAGE_BLOB_ENDPOINT", f"https://{account}.blob.core.windows.net")
        queue_ep = env.get("STORAGE_QUEUE_ENDPOINT", f"https://{account}.queue.core.windows.net")
        table_ep = env.get("STORAGE_TABLE_ENDPOINT", f"https://{account}.table.core.windows.net")
        self._container = BlobServiceClient(blob_ep, credential=cred).get_container_client(
            env.get("STORAGE_CONTAINER", "images")
        )
        # Same base64 encoding as the API producer (D-020); QueueClient built directly
        # because get_queue_client() drops the encode policy. No decode policy: raw text is
        # decoded per message in parse_message, so one bad message can't break a batch.
        self._queue = QueueClient(
            queue_ep,
            env.get("STORAGE_QUEUE", "image-jobs"),
            credential=cred,
            message_encode_policy=TextBase64EncodePolicy(),
        )
        self._table = TableServiceClient(table_ep, credential=cred).get_table_client(
            env.get("STORAGE_TABLE", "images")
        )
        self._merge = UpdateMode.MERGE
        self._visibility = int(env.get("JOB_VISIBILITY_TIMEOUT", "60"))

    def receive(self, max_messages: int) -> list[Job]:
        jobs = []
        for msg in self._queue.receive_messages(
            max_messages=max_messages, visibility_timeout=self._visibility
        ):
            body = decode_message(msg.content)
            image_id = job_id(body)
            valid_attempt, attempt = overview_attempt(body)
            if image_id is None or not valid_attempt:
                log.warning("dropping malformed message id=%s", msg.id)
                self._queue.delete_message(msg)
                self._metrics.jobs.labels("malformed").inc()
                continue
            jobs.append(
                Job(
                    image_id=image_id,
                    dequeue_count=msg.dequeue_count or 1,
                    raw=msg,
                    message_id=msg.id,
                    trace=trace_carrier(body),
                    overview_attempt=attempt,
                )
            )
        return jobs

    def delete(self, job: Job) -> None:
        with _tracer.start_as_current_span("queue.delete", kind=SpanKind.CLIENT):
            self._queue.delete_message(job.raw)

    def enqueue_overview_retry(self, image_id: str, attempt: int, delay: int) -> None:
        """Send an overview-only job that becomes visible after ``delay`` seconds."""
        with _tracer.start_as_current_span("queue.publish", kind=SpanKind.PRODUCER):
            carrier: dict[str, str] = {}
            propagate.inject(carrier)  # the retry's span continues this trace
            body: dict[str, Any] = {"id": image_id, "overview_attempt": attempt}
            if carrier := trace_carrier({"trace": carrier}):
                body["trace"] = carrier
            self._queue.send_message(json.dumps(body), visibility_timeout=delay)

    def download(self, name: str) -> bytes:
        with _tracer.start_as_current_span("blob.download", kind=SpanKind.CLIENT):
            return self._container.download_blob(name).readall()

    def upload_thumbnail(self, name: str, data: bytes) -> None:
        from azure.storage.blob import ContentSettings

        with _tracer.start_as_current_span("blob.upload", kind=SpanKind.CLIENT):
            self._container.upload_blob(
                name,
                data,
                overwrite=True,
                content_settings=ContentSettings(content_type="image/webp"),
            )

    def update_record(self, image_id: str, fields: dict[str, Any]) -> None:
        """Merge fields into the record, unless the image is being deleted.

        The write is conditional on the ETag of the record just checked: a delete that
        starts in between makes it fail, and the next round sees the tombstone.
        """
        for _ in range(CONFLICT_ATTEMPTS):
            etag = self._live_etag(image_id)
            entity = {"PartitionKey": image_id, "RowKey": PARTITION_ROW, **fields}
            with _tracer.start_as_current_span("table.update", kind=SpanKind.CLIENT):
                try:
                    self._table.update_entity(
                        entity,
                        mode=self._merge,
                        etag=etag,
                        match_condition=MatchConditions.IfNotModified,
                    )
                    return
                except (ResourceModifiedError, ResourceNotFoundError):
                    continue  # changed or deleted since the read: look again
        raise RuntimeError("record kept changing")

    def check_live(self, image_id: str) -> None:
        self._live_etag(image_id)

    def _live_etag(self, image_id: str) -> str:
        """The record's ETag. Raises ImageDeletedError if it is gone or being deleted."""
        try:
            entity = self._table.get_entity(image_id, PARTITION_ROW)
        except ResourceNotFoundError as e:
            # A missing table is an outage or a misconfiguration, not a deleted image.
            if getattr(e, "error_code", None) == "TableNotFound":
                raise
            raise ImageDeletedError from None
        if entity.get("status") == DELETING:
            raise ImageDeletedError
        return entity.metadata["etag"]

    def delete_thumbnail(self, name: str) -> None:
        with (
            _tracer.start_as_current_span("blob.delete", kind=SpanKind.CLIENT),
            suppress(ResourceNotFoundError),
        ):
            self._container.delete_blob(name)

    def get_cached_overview(self, digest: str) -> str | None:
        # Cache rows share the images table under "ovh-<sha256>": image IDs are 22
        # alphanumerics, so the two key spaces can't collide (docs/m-ai-plan.md).
        try:
            entity = self._table.get_entity(f"ovh-{digest}", "overview")
        except ResourceNotFoundError:
            return None
        text = entity.get("text")
        return text if isinstance(text, str) and text else None

    def put_cached_overview(self, digest: str, text: str) -> None:
        from azure.data.tables import UpdateMode

        entity = {"PartitionKey": f"ovh-{digest}", "RowKey": "overview", "text": text}
        with _tracer.start_as_current_span("table.upsert", kind=SpanKind.CLIENT):
            self._table.upsert_entity(entity, mode=UpdateMode.REPLACE)

    def delete_cached_overview(self, digest: str) -> None:
        with _tracer.start_as_current_span("table.delete", kind=SpanKind.CLIENT):
            self._table.delete_entity(f"ovh-{digest}", "overview")  # ignores "not found"

    def queue_depth(self) -> int:
        # Get Queue Metadata: the service's approximate count, not exact (by design).
        # Blocking call on the job loop, so bound the stall: `timeout` is the server-side
        # limit; connection/read timeouts bound the client side; no retries (the poller
        # tries again next interval). Any failure raises and QueueDepthPoller sets NaN.
        props = self._queue.get_queue_properties(
            timeout=QUEUE_DEPTH_TIMEOUT,
            connection_timeout=QUEUE_DEPTH_TIMEOUT,
            read_timeout=QUEUE_DEPTH_TIMEOUT,
            retry_total=0,
        )
        return props.approximate_message_count


class Stopper:
    """SIGTERM/SIGINT → finish the current job, then exit (Kubernetes graceful shutdown)."""

    def __init__(self) -> None:
        self.stopped = False
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)

    def _stop(self, *_: object) -> None:
        log.info("shutdown requested")
        self.stopped = True


class PeakHold:
    """Feeds worker_max_dequeue_count, holding a peak for ``hold`` seconds.

    A retried job is invisible for JOB_VISIBILITY_TIMEOUT between attempts, so the last
    poll's value would drop back to 0 within seconds and a 30s scrape would rarely see
    it. Holding the peak for longer than the visibility timeout keeps a job that keeps
    coming back visible on every scrape until it stops coming back.
    """

    def __init__(
        self,
        setter: Callable[[float], None],
        hold: float = 90.0,  # run() passes JOB_VISIBILITY_TIMEOUT + 30
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._set, self._hold, self._clock = setter, hold, clock
        self._peak, self._since = 0, clock()

    def observe(self, value: int) -> None:
        now = self._clock()
        if value >= self._peak or now - self._since >= self._hold:
            self._peak, self._since = value, now
            self._set(value)


def run(
    backend: Backend,
    processor: Processor,
    stopper: Stopper,
    idle_sleep: float = 2.0,
    metrics: WorkerMetrics | None = None,
    overview: OverviewStep | None = None,
) -> None:
    m = metrics or default_metrics()
    depth = QueueDepthPoller(backend.queue_depth, m)
    # Hold longer than the time a retried job stays invisible, whatever it is configured to.
    visibility = int(os.environ.get("JOB_VISIBILITY_TIMEOUT", "60"))
    dequeue_gauge = PeakHold(m.max_dequeue_count.set, hold=visibility + 30)
    while not stopper.stopped:
        depth.maybe_refresh()  # cheap no-op except once per interval; never raises
        try:
            jobs = backend.receive(max_messages=8)
        except Exception:
            log.exception("receive failed; backing off")
            time.sleep(idle_sleep * 5)
            continue
        # A6: a job that keeps coming back shows here before it is retired as poison.
        dequeue_gauge.observe(max((job.dequeue_count for job in jobs), default=0))
        if not jobs:
            time.sleep(idle_sleep)
            continue
        for job in jobs:
            handle(job, backend, processor, m, overview)
            if stopper.stopped:
                break


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # The Azure SDK logs every HTTP request/response at INFO; keep only warnings.
    logging.getLogger("azure").setLevel(logging.WARNING)
    configure_tracing()  # no-op without APPLICATIONINSIGHTS_CONNECTION_STRING
    start_metrics_server(int(os.environ.get("METRICS_PORT") or "0"))
    metrics = default_metrics()
    backend = AzureBackend(metrics)
    run(
        backend,
        ThumbnailProcessor(),
        Stopper(),
        metrics=metrics,
        overview=overview_from_env(backend, metrics),
    )


def overview_from_env(cache: Any, metrics: WorkerMetrics) -> OverviewStep | None:
    """The AI overview step, or None when AZURE_OPENAI_ENDPOINT is unset (local, tests)."""
    endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
    if not endpoint:
        log.info("AI overview disabled: AZURE_OPENAI_ENDPOINT not set")
        return None
    from .overview import DEFAULT_API_VERSION, AzureOpenAIModel, OverviewStep, Prices

    deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1-mini")
    model = AzureOpenAIModel(
        endpoint,
        deployment,
        api_version=os.environ.get("AZURE_OPENAI_API_VERSION", DEFAULT_API_VERSION),
    )
    prices = Prices(
        input_per_m=float(os.environ.get("OVERVIEW_PRICE_IN_PER_M", "0.40")),
        output_per_m=float(os.environ.get("OVERVIEW_PRICE_OUT_PER_M", "1.60")),
    )
    return OverviewStep(model, cache, metrics, prices=prices, model_name=deployment)


if __name__ == "__main__":
    main()
