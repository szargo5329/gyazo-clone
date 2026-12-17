"""Storage access behind a small interface, so routes are testable without Azure.

One SAS code path (D-019): ``generate_blob_sas`` is always used; only the signing
material differs. ``key`` mode signs with the account key (Azurite only), ``entra``
mode with a cached user-delegation key obtained via DefaultAzureCredential.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from azure.core import MatchConditions
from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.data.tables import TableServiceClient, UpdateMode
from azure.storage.blob import (
    BlobSasPermissions,
    BlobServiceClient,
    ContentSettings,
    UserDelegationKey,
    generate_blob_sas,
)
from azure.storage.queue import QueueClient, TextBase64EncodePolicy
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind

from .config import Settings

PARTITION_ROW = "meta"  # one entity per image: PartitionKey=<id>, RowKey="meta"
# History index (D-048), in the same table: PartitionKey="idx", RowKey=<inverted ms>_<id>, so
# the newest upload sorts first. Image IDs are 22 characters, so the key can't collide.
INDEX_PARTITION = "idx"
MAX_MS = 10**13 - 1  # 13 digits: enough until the year 2286

CACHE_PREFIX = "ovh-"  # cached overviews, "ovh-<sha256>" (gyazo_worker.worker)

DELETING = "deleting"  # status of a half-deleted image: public routes treat it as gone
# What survives the first delete step: enough to finish a retry, nothing about the content.
TOMBSTONE_FIELDS = ("content_type", "size", "created_at", "overview_key")
CONFLICT_ATTEMPTS = 5  # re-reads when another writer changed the row in between
INDEX_TIMEOUT = 2  # seconds, to connect and again to wait for the answer

# Spans here carry fixed names and attributes only: never image IDs, blob names or URLs.
_tracer = trace.get_tracer("gyazo_api.storage")
TRACE_KEYS = ("traceparent", "tracestate")  # W3C trace context; baggage is never sent


def job_message(image_id: str) -> str:
    """The queue job body: {"id": ..., "trace": {"traceparent": ...}} (D-020, D-039).

    The current trace context goes in the body because a queue message has no headers.
    "trace" is omitted when no span is recording, and the worker accepts its absence.
    """
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    body: dict[str, object] = {"id": image_id}
    context = {k: carrier[k] for k in TRACE_KEYS if k in carrier}
    if context:
        body["trace"] = context
    return json.dumps(body)


def index_row_key(image_id: str, created_at: str) -> str:
    """Derived from the record alone, so upload, backfill and delete agree on it."""
    ms = int(datetime.fromisoformat(created_at).timestamp() * 1000)
    return f"{MAX_MS - ms:013d}_{image_id}"


@dataclass
class ImageRecord:
    id: str
    status: str
    content_type: str
    size: int
    created_at: str
    width: int | None = None
    height: int | None = None
    thumb_blob: str | None = None
    # AI overview (M-AI): plain text from the worker; status pending | ready | failed,
    # or None for images processed before M-AI.
    overview: str | None = None
    overview_status: str | None = None
    overview_key: str | None = None  # digest of the cached overview (worker)


class Store(Protocol):
    def put_image(self, name: str, data: bytes, content_type: str) -> None: ...
    def create_record(self, record: ImageRecord) -> None: ...
    def get_record(self, image_id: str) -> ImageRecord | None: ...
    def enqueue(self, image_id: str) -> None: ...
    def sign_read_url(self, name: str) -> str: ...
    def ping(self) -> None: ...
    def add_index(self, row_key: str) -> None: ...
    def list_index(self, after: str | None, page_size: int) -> Iterator[str]: ...
    def mark_deleting(self, image_id: str) -> ImageRecord | None: ...
    def delete_blob(self, name: str) -> None: ...
    def delete_cached_overview(self, digest: str) -> None: ...
    def delete_index(self, row_key: str) -> None: ...
    def delete_record(self, image_id: str) -> None: ...


def record_from_entity(entity: dict[str, Any]) -> ImageRecord:
    return ImageRecord(
        id=entity["PartitionKey"],
        status=entity["status"],
        content_type=entity["content_type"],
        size=int(entity["size"]),
        created_at=entity["created_at"],
        width=entity.get("width"),
        height=entity.get("height"),
        thumb_blob=entity.get("thumb_blob"),
        overview=entity.get("overview"),
        overview_status=entity.get("overview_status"),
        overview_key=entity.get("overview_key"),
    )


class AzureStore:
    def __init__(self, s: Settings) -> None:
        self._s = s
        if s.auth_mode == "key":
            assert s.account_key  # noqa: S101 - guaranteed by Settings
            cred: Any = AzureNamedKeyCredential(s.account_name, s.account_key)
        else:
            from azure.identity import DefaultAzureCredential

            cred = DefaultAzureCredential()
        self._blob_svc = BlobServiceClient(s.blob_endpoint, credential=cred)
        self._container = self._blob_svc.get_container_client(s.container)
        # Queue encoding is pinned explicitly in producer and consumer so they can't drift
        # (D-020). QueueClient is built directly: QueueServiceClient.get_queue_client() does
        # NOT pass message_encode_policy through, which silently sent plain text before.
        self._queue = QueueClient(
            s.queue_endpoint,
            s.queue,
            credential=cred,
            message_encode_policy=TextBase64EncodePolicy(),
        )
        self._table = TableServiceClient(s.table_endpoint, credential=cred).get_table_client(
            s.table
        )
        self._udk: UserDelegationKey | None = None
        self._udk_expiry = datetime.min.replace(tzinfo=UTC)
        self._udk_lock = threading.Lock()

    def ensure_resources(self) -> None:
        """Local dev only: in Azure, Terraform owns these and the API can't create them."""
        for create in (
            self._container.create_container,
            self._queue.create_queue,
            self._table.create_table,
        ):
            with contextlib.suppress(ResourceExistsError):
                create()

    def put_image(self, name: str, data: bytes, content_type: str) -> None:
        with _tracer.start_as_current_span("blob.upload", kind=SpanKind.CLIENT):
            self._container.upload_blob(
                name,
                data,
                overwrite=False,
                content_settings=ContentSettings(content_type=content_type),
            )

    def create_record(self, record: ImageRecord) -> None:
        entity = {k: v for k, v in record.__dict__.items() if v is not None and k != "id"}
        entity |= {"PartitionKey": record.id, "RowKey": PARTITION_ROW}
        with _tracer.start_as_current_span("table.insert", kind=SpanKind.CLIENT):
            self._table.create_entity(entity)

    def get_record(self, image_id: str) -> ImageRecord | None:
        try:
            return record_from_entity(self._table.get_entity(image_id, PARTITION_ROW))
        except ResourceNotFoundError:
            return None

    def add_index(self, row_key: str) -> None:
        # Bounded to about 2 x INDEX_TIMEOUT: it runs inside the upload request, which
        # succeeds without it. No retries: the SDK would also wait out a Retry-After header.
        # This covers the table request itself, not a DNS lookup or an Entra token refresh.
        with _tracer.start_as_current_span("table.upsert", kind=SpanKind.CLIENT):
            self._table.upsert_entity(
                {"PartitionKey": INDEX_PARTITION, "RowKey": row_key},
                mode=UpdateMode.REPLACE,
                retry_total=0,
                connection_timeout=INDEX_TIMEOUT,
                read_timeout=INDEX_TIMEOUT,
            )

    def list_index(self, after: str | None, page_size: int) -> Iterator[str]:
        """Index row keys in order (newest first), starting after ``after``."""
        rows = self._table.query_entities(
            "PartitionKey eq @pk and RowKey gt @after",
            parameters={"pk": INDEX_PARTITION, "after": after or ""},
            results_per_page=page_size,
        )
        for row in rows:
            yield row["RowKey"]

    def mark_deleting(self, image_id: str) -> ImageRecord | None:
        """Replace the record with a tombstone. None if there is no record.

        Conditional on the ETag, so an overview_key the worker wrote meanwhile isn't lost.
        """
        for _ in range(CONFLICT_ATTEMPTS):
            try:
                entity = self._table.get_entity(image_id, PARTITION_ROW)
                if entity["status"] != DELETING:
                    etag = entity.metadata["etag"]
                    kept = {k: entity[k] for k in TOMBSTONE_FIELDS if k in entity}
                    entity = {
                        "PartitionKey": image_id,
                        "RowKey": PARTITION_ROW,
                        "status": DELETING,
                        **kept,
                    }
                    with _tracer.start_as_current_span("table.update", kind=SpanKind.CLIENT):
                        self._table.update_entity(
                            entity,
                            mode=UpdateMode.REPLACE,
                            etag=etag,
                            match_condition=MatchConditions.IfNotModified,
                        )
            except ResourceModifiedError:
                continue
            except ResourceNotFoundError:
                return None
            return record_from_entity(entity)
        raise RuntimeError("record kept changing")

    def delete_blob(self, name: str) -> None:
        with (
            _tracer.start_as_current_span("blob.delete", kind=SpanKind.CLIENT),
            contextlib.suppress(ResourceNotFoundError),
        ):
            self._container.delete_blob(name)

    def _delete_row(self, partition_key: str, row_key: str) -> None:
        with _tracer.start_as_current_span("table.delete", kind=SpanKind.CLIENT):
            self._table.delete_entity(partition_key, row_key)  # the SDK ignores "not found"

    def delete_cached_overview(self, digest: str) -> None:
        self._delete_row(f"{CACHE_PREFIX}{digest}", "overview")

    def delete_index(self, row_key: str) -> None:
        self._delete_row(INDEX_PARTITION, row_key)

    def delete_record(self, image_id: str) -> None:
        self._delete_row(image_id, PARTITION_ROW)

    def scan(self) -> Iterator[dict[str, Any]]:
        """Every row of the table. For backfill_index only, never in a request."""
        yield from self._table.list_entities()

    def link_overview(self, image_id: str, digest: str) -> None:
        """Backfill: note which cache row holds this image's description, unless the image
        changed or was deleted meanwhile."""
        with contextlib.suppress(ResourceModifiedError, ResourceNotFoundError):
            entity = self._table.get_entity(image_id, PARTITION_ROW)
            if entity["status"] == DELETING or entity.get("overview_key"):
                return
            self._table.update_entity(
                {"PartitionKey": image_id, "RowKey": PARTITION_ROW, "overview_key": digest},
                mode=UpdateMode.MERGE,
                etag=entity.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )

    def enqueue(self, image_id: str) -> None:
        # OTel messaging conventions: a PRODUCER span whose context the worker continues.
        with _tracer.start_as_current_span(
            "queue.publish",
            kind=SpanKind.PRODUCER,
            attributes={
                "messaging.system": "azure_storage_queue",
                "messaging.destination.name": self._s.queue,
                "messaging.operation.type": "publish",
            },
        ):
            self._queue.send_message(job_message(image_id))  # injected inside the span

    def _delegation_key(self, now: datetime) -> UserDelegationKey:
        # Cache the key for 1h and refresh 10 min early; one key signs many SAS URLs.
        with self._udk_lock:
            if self._udk is None or now >= self._udk_expiry - timedelta(minutes=10):
                start = now - timedelta(minutes=5)
                expiry = now + timedelta(hours=1)
                self._udk = self._blob_svc.get_user_delegation_key(start, expiry)
                self._udk_expiry = expiry
            return self._udk

    def sign_read_url(self, name: str) -> str:
        now = datetime.now(UTC)
        common: dict[str, Any] = {
            "account_name": self._s.account_name,
            "container_name": self._s.container,
            "blob_name": name,
            "permission": BlobSasPermissions(read=True),
            "start": now - timedelta(minutes=1),  # tolerate small clock skew
            "expiry": now + timedelta(seconds=self._s.sas_ttl_seconds),
            # Storage answers with this header: a deleted image must not live on in a cache.
            "cache_control": "no-store",
        }
        if self._s.auth_mode == "key":
            sas = generate_blob_sas(account_key=self._s.account_key, **common)
        else:
            sas = generate_blob_sas(user_delegation_key=self._delegation_key(now), **common)
        base = self._s.blob_public_endpoint.rstrip("/")
        return f"{base}/{self._s.container}/{name}?{sas}"

    def ping(self) -> None:
        # A cheap authenticated call that only needs the roles the API already has.
        next(iter(self._table.query_entities("PartitionKey eq '__none__'")), None)
