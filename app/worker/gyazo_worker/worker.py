"""Queue worker loop: receive job → process → write thumbnail + metadata → delete job.

Delivery is at-least-once, so handling is idempotent (thumbnail overwrite, entity merge).
Failures:
- invalid image          → mark ``failed`` and delete the job (retrying can't help)
- transient error        → leave the job; it reappears after the visibility timeout
- dequeued MAX_ATTEMPTS+ → poison: mark ``failed`` and delete, so one bad job can't loop forever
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
from dataclasses import dataclass
from typing import Any, Protocol

from azure.core.exceptions import ResourceNotFoundError

from .metrics import QueueDepthPoller, WorkerMetrics, start_metrics_server
from .processor import InvalidImageError, Processor, ThumbnailProcessor

log = logging.getLogger("gyazo_worker")

MAX_ATTEMPTS = 5
QUEUE_DEPTH_TIMEOUT = 5  # seconds, per Get Queue Metadata call (it runs on the job loop)
PARTITION_ROW = "meta"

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


@dataclass
class Job:
    image_id: str
    dequeue_count: int
    raw: Any  # the SDK message, needed to delete it


class Backend(Protocol):
    def receive(self, max_messages: int) -> list[Job]: ...
    def delete(self, job: Job) -> None: ...
    def download(self, name: str) -> bytes: ...
    def upload_thumbnail(self, name: str, data: bytes) -> None: ...
    def update_record(self, image_id: str, fields: dict[str, Any]) -> None: ...
    def queue_depth(self) -> int: ...


def _give_up(job: Job, backend: Backend, error: str) -> str:
    backend.update_record(job.image_id, {"status": "failed", "error": error})
    backend.delete(job)
    return "failed"


def handle(
    job: Job, backend: Backend, processor: Processor, metrics: WorkerMetrics | None = None
) -> str:
    """Process one job. Returns the outcome for logs/tests: done | failed | retry.

    Never raises: any error either retries (job reappears after the visibility timeout)
    or, past MAX_ATTEMPTS, marks the image failed. A crash here would kill the worker.
    """
    m = metrics or default_metrics()
    start = time.perf_counter()
    outcome, result = _handle(job, backend, processor)
    m.jobs.labels(result).inc()
    m.duration.observe(time.perf_counter() - start)
    return outcome


def _handle(job: Job, backend: Backend, processor: Processor) -> tuple[str, str]:
    """handle() without metrics: returns (outcome, metrics result label)."""
    image_id = job.image_id
    try:
        # Checked before any work: a job that keeps killing the process (e.g. OOM)
        # never reaches an except block, but its dequeue count still climbs.
        if job.dequeue_count > MAX_ATTEMPTS:
            log.error("poison job id=%s dequeued %d times", image_id, job.dequeue_count)
            return _give_up(job, backend, "too many attempts"), "poison"
        try:
            result = processor.process(backend.download(blob_name(image_id)))
        except InvalidImageError as e:
            log.warning("invalid image id=%s: %s", image_id, e)
            return _give_up(job, backend, "invalid image"), "invalid"
        backend.upload_thumbnail(thumb_blob_name(image_id), result.thumbnail)
        backend.update_record(
            image_id,
            {
                "status": "ready",
                "width": result.width,
                "height": result.height,
                "format": result.format,
                "thumb_blob": thumb_blob_name(image_id),
            },
        )
        backend.delete(job)
    except Exception:
        if job.dequeue_count >= MAX_ATTEMPTS:
            log.exception("giving up id=%s after %d attempts", image_id, job.dequeue_count)
            try:
                return _give_up(job, backend, "processing error"), "poison"
            except ResourceNotFoundError:
                # The record is gone (deleted image): nothing to mark, just drop the job,
                # or it would retry forever.
                log.warning("record id=%s no longer exists; dropping job", image_id)
                backend.delete(job)
                return "failed", "poison"
            except Exception:
                log.exception("could not mark id=%s failed; it will be retried", image_id)
                return "retry", "error"
        log.exception("transient failure id=%s attempt=%d", image_id, job.dequeue_count)
        return "retry", "error"
    log.info("processed id=%s %dx%d", image_id, result.width, result.height)
    return "done", "ok"


_ID = re.compile(r"^[0-9A-Za-z]{22}$")  # same shape as the API's image IDs


def parse_message(content: str) -> str | None:
    """Decode a base64 JSON job {"id": ...} (D-020). Returns None for anything malformed.

    Decoding happens here, not in the SDK's decode policy, so one bad message can be
    dropped on its own instead of failing the whole receive batch.
    """
    try:
        image_id = json.loads(base64.b64decode(content, validate=True))["id"]
    except (ValueError, KeyError, TypeError, binascii.Error):
        return None
    return image_id if isinstance(image_id, str) and _ID.match(image_id) else None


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
            image_id = parse_message(msg.content)
            if image_id is None:
                log.warning("dropping malformed message id=%s", msg.id)
                self._queue.delete_message(msg)
                self._metrics.jobs.labels("malformed").inc()
                continue
            jobs.append(Job(image_id=image_id, dequeue_count=msg.dequeue_count or 1, raw=msg))
        return jobs

    def delete(self, job: Job) -> None:
        self._queue.delete_message(job.raw)

    def download(self, name: str) -> bytes:
        return self._container.download_blob(name).readall()

    def upload_thumbnail(self, name: str, data: bytes) -> None:
        from azure.storage.blob import ContentSettings

        self._container.upload_blob(
            name, data, overwrite=True, content_settings=ContentSettings(content_type="image/webp")
        )

    def update_record(self, image_id: str, fields: dict[str, Any]) -> None:
        entity = {"PartitionKey": image_id, "RowKey": PARTITION_ROW, **fields}
        self._table.update_entity(entity, mode=self._merge)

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


def run(
    backend: Backend,
    processor: Processor,
    stopper: Stopper,
    idle_sleep: float = 2.0,
    metrics: WorkerMetrics | None = None,
) -> None:
    m = metrics or default_metrics()
    depth = QueueDepthPoller(backend.queue_depth, m)
    while not stopper.stopped:
        depth.maybe_refresh()  # cheap no-op except once per interval; never raises
        try:
            jobs = backend.receive(max_messages=8)
        except Exception:
            log.exception("receive failed; backing off")
            time.sleep(idle_sleep * 5)
            continue
        if not jobs:
            time.sleep(idle_sleep)
            continue
        for job in jobs:
            handle(job, backend, processor, m)
            if stopper.stopped:
                break


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # The Azure SDK logs every HTTP request/response at INFO; keep only warnings.
    logging.getLogger("azure").setLevel(logging.WARNING)
    start_metrics_server(int(os.environ.get("METRICS_PORT") or "0"))
    metrics = default_metrics()
    run(AzureBackend(metrics), ThumbnailProcessor(), Stopper(), metrics=metrics)


if __name__ == "__main__":
    main()
