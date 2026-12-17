"""History and delete (D-048): the routes on the real AzureStore, over an in-memory table and
container that raise the SDK's own errors and enforce ETags. The worker race runs the real
worker backend against the same storage."""

from __future__ import annotations

import io
import itertools
import json
import socket
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from azure.core import MatchConditions
from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import (
    HttpResponseError,
    ResourceModifiedError,
    ResourceNotFoundError,
    ServiceResponseError,
)
from azure.core.pipeline.transport import HttpTransport
from azure.data.tables import TableClient, TableEntity, UpdateMode
from fastapi.testclient import TestClient
from PIL import Image
from prometheus_client import CollectorRegistry

from gyazo_api import backfill_index, history
from gyazo_api.backfill_index import backfill
from gyazo_api.main import create_app
from gyazo_api.storage import INDEX_TIMEOUT, AzureStore, ImageRecord, index_row_key
from gyazo_worker.metrics import WorkerMetrics
from gyazo_worker.overview import Overview, OverviewStep
from gyazo_worker.processor import ThumbnailProcessor
from gyazo_worker.worker import AzureBackend, ImageDeletedError, Job, handle

from .test_api import KEY, PNG, RecordingQueue, make_settings, upload

AUTH = {"X-API-Key": KEY}
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
FAKE_KEY = "ZmFrZWZha2U="  # base64 of "fakefake"


class FakeTable:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}
        self.etags: dict[tuple[str, str], str] = {}
        self._etag = itertools.count(1)
        self.before: Callable[[str, tuple], None] = lambda op, key: None

    def _put(self, key, row) -> None:
        self.rows[key] = row
        self.etags[key] = f'W/"{next(self._etag)}"'

    def _entity(self, key) -> TableEntity:
        entity = TableEntity(self.rows[key])
        entity._metadata = {"etag": self.etags[key]}
        return entity

    def create_entity(self, entity) -> None:
        key = (entity["PartitionKey"], entity["RowKey"])
        self.before("create", key)
        assert key not in self.rows
        self._put(key, dict(entity))

    def get_entity(self, partition_key, row_key) -> TableEntity:
        key = (partition_key, row_key)
        self.before("get", key)
        if key not in self.rows:
            raise ResourceNotFoundError("not found")
        return self._entity(key)

    def update_entity(self, entity, mode, etag, match_condition) -> None:
        key = (entity["PartitionKey"], entity["RowKey"])
        self.before("update", key)
        assert match_condition == MatchConditions.IfNotModified
        if key not in self.rows:
            raise ResourceNotFoundError("not found")
        if self.etags[key] != etag:
            raise ResourceModifiedError("etag mismatch")
        self._put(key, (self.rows[key] if mode == UpdateMode.MERGE else {}) | dict(entity))

    def upsert_entity(self, entity, mode, **kwargs) -> None:
        key = (entity["PartitionKey"], entity["RowKey"])
        self.before("upsert", key)
        self._put(key, dict(entity))

    def delete_entity(self, partition_key, row_key) -> None:
        self.before("delete", (partition_key, row_key))
        self.rows.pop((partition_key, row_key), None)  # like the SDK: no error if missing

    def query_entities(self, query_filter, parameters, results_per_page):
        assert query_filter == "PartitionKey eq @pk and RowKey gt @after"
        self.before("query", (parameters["pk"], parameters["after"]))
        for key in sorted(self.rows):
            if key[0] == parameters["pk"] and key[1] > parameters["after"]:
                yield self._entity(key)

    def list_entities(self):
        for key in sorted(self.rows):
            yield self._entity(key)


class FakeContainer:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.before: Callable[[str, str], None] = lambda op, name: None

    def upload_blob(self, name, data, overwrite, content_settings) -> None:
        self.before("upload", name)
        self.blobs[name] = data

    def download_blob(self, name):
        self.before("download", name)
        if name not in self.blobs:
            raise ResourceNotFoundError("not found")
        data = self.blobs[name]
        return type("Stream", (), {"readall": lambda self: data})()

    def delete_blob(self, name) -> None:
        self.before("delete", name)
        if name not in self.blobs:
            raise ResourceNotFoundError("not found")
        del self.blobs[name]


@pytest.fixture
def store() -> AzureStore:
    s = AzureStore.__new__(AzureStore)  # skip __init__: no Azure clients
    s._s = make_settings(account_key=FAKE_KEY)
    s._table, s._container, s._queue = FakeTable(), FakeContainer(), RecordingQueue()
    return s


@pytest.fixture
def client(store, tmp_path) -> TestClient:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    return TestClient(create_app(make_settings(static_dir=tmp_path), store))


def add(store: AzureStore, letter: str, minutes: int = 0, index: bool = True, **fields) -> str:
    image_id = letter * 22
    created = (T0 + timedelta(minutes=minutes)).isoformat()
    record = ImageRecord(image_id, "ready", "image/png", 40, created, **fields)
    store._container.blobs[f"img/{image_id}"] = PNG
    store._container.blobs[f"thumb/{image_id}.webp"] = b"webp"
    store.create_record(record)
    if index:
        store.add_index(index_row_key(image_id, created))
    return image_id


def is_empty(store: AzureStore) -> bool:
    return store._table.rows == {} and store._container.blobs == {}


def ids(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def assert_gone(client: TestClient, image_id: str) -> None:
    for path in (f"/i/{image_id}", f"/v/{image_id}", f"/api/images/{image_id}"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 404, path
        assert r.headers["cache-control"] == "no-store"


# --- the key ----------------------------------------------------------------------


@pytest.mark.parametrize("key", [None, "", "wrong" * 4, KEY + "x"])
def test_listing_and_delete_need_the_key_and_reveal_nothing(client, store, key):
    image_id = add(store, "A")
    headers = {} if key is None else {"X-API-Key": key}

    def must_not_run(op, row):
        raise AssertionError("storage used without the key")

    store._table.before = store._container.before = must_not_run
    answers = [
        client.get("/api/images", headers=headers),
        client.get("/api/images?cursor=bad&limit=x", headers=headers),
        client.get(f"/api/images?key={KEY}&x-api-key={KEY}", headers=headers),  # header only
        client.delete(f"/api/images/{image_id}", headers=headers),
        client.delete("/api/images/" + "Z" * 22, headers=headers),
        client.delete("/api/images/not-an-id", headers=headers),
    ]
    for r in answers:
        assert r.status_code == 401
        assert r.json() == {"detail": "invalid or missing API key"}
        assert r.headers["cache-control"] == "no-store"


def test_history_page_is_the_static_ui(client):
    r = client.get("/history")
    assert (r.status_code, r.headers["cache-control"]) == (200, "no-store")
    assert r.headers["x-robots-tag"] == "noindex"


# --- listing ----------------------------------------------------------------------


def test_uploads_are_listed_newest_first(client, store):
    a, b = add(store, "A", 0), add(store, "B", 1)
    uploaded = upload(client, PNG).json()["id"]  # any client, ShareX included
    r = client.get("/api/images", headers=AUTH)
    listed = ids(r)
    assert set(listed) == {a, b, uploaded} and listed.index(b) < listed.index(a)
    assert r.json()["next_cursor"] is None
    assert r.headers["cache-control"] == "no-store"
    item = r.json()["items"][listed.index(uploaded)]
    assert item["status"] == "pending" and item["created_at"]


def test_index_key_sorts_newest_first():
    keys = [index_row_key("A" * 22, (T0 + timedelta(days=d)).isoformat()) for d in range(900)]
    assert keys == sorted(keys, reverse=True)
    assert index_row_key("A" * 22, "1970-01-01T00:00:00+00:00") == "9" * 13 + "_" + "A" * 22


def test_pages_cover_everything_once(client, store):
    expected = [add(store, letter, i) for i, letter in enumerate("ABCDE")][::-1]
    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        r = client.get("/api/images", params=params, headers=AUTH)
        seen += ids(r)
        pages += 1
        cursor = r.json()["next_cursor"]
        if cursor is None:
            break
        assert not any(image_id in cursor for image_id in expected)  # it goes into URLs
    assert (seen, pages) == (expected, 3)


def test_uploads_of_the_same_millisecond_are_not_split(client, store):
    for letter in "ABC":
        add(store, letter, 1)
    old = add(store, "D", 0)
    first = client.get("/api/images?limit=1", headers=AUTH)
    assert sorted(ids(first)) == ["A" * 22, "B" * 22, "C" * 22]
    cursor = first.json()["next_cursor"]
    assert ids(client.get(f"/api/images?limit=1&cursor={cursor}", headers=AUTH)) == [old]


def test_index_rows_without_a_record_are_skipped(client, store):
    live = add(store, "A", 0)
    add(store, "B", 1)
    del store._table.rows[("B" * 22, "meta")]
    store.add_index("0000000000000_junk")
    assert ids(client.get("/api/images", headers=AUTH)) == [live]
    r = client.get("/api/images?limit=1", headers=AUTH)  # an empty page can still continue
    assert ids(r) == [] and r.json()["next_cursor"]


@pytest.mark.parametrize(
    "query",
    ["limit=0", "limit=51", "limit=x", "cursor=", "cursor=1", "cursor=" + "1" * 14]
    + ["cursor=123456789012'", "cursor=" + "%D9%A1" * 13, "cursor=1234567890123%0A"],
)
def test_bad_paging_parameters_are_refused(client, query):
    assert client.get(f"/api/images?{query}", headers=AUTH).status_code == 422


def test_listing_failure_is_503_and_logs_no_id(client, store, caplog):
    image_id = add(store, "A")

    def down(op, key):
        raise ConnectionError(f"url: /images/{image_id}")

    store._table.before = down
    r = client.get("/api/images", headers=AUTH)
    assert (r.status_code, r.json()) == (503, {"detail": "storage temporarily unavailable"})
    assert "ConnectionError" in caplog.text and image_id not in caplog.text


def test_upload_survives_a_failed_index_write(client, store, caplog):
    def no_index(op, key):
        if key[0] == "idx":
            raise ConnectionError(f"url: {key}")

    store._table.before = no_index
    r = upload(client, PNG)
    image_id = r.json()["id"]
    assert r.status_code == 201
    assert json.loads(store._queue.sent[0])["id"] == image_id
    warnings = [x.getMessage() for x in caplog.records if x.levelname == "WARNING"]
    assert warnings == ["history index write failed: ConnectionError"]
    assert client.get(f"/api/images/{image_id}").status_code == 200
    store._table.before = lambda op, key: None
    backfill(store, apply=True)
    assert ids(client.get("/api/images", headers=AUTH)) == [image_id]


# --- delete -----------------------------------------------------------------------


def cache(store: AzureStore, digest: str, text: str) -> None:
    row = {"PartitionKey": f"ovh-{digest}", "RowKey": "overview", "text": text}
    store._table.upsert_entity(row, None)


def test_delete_removes_everything(client, store):
    image_id = add(store, "A", overview="A login page.", overview_key="d1")
    cache(store, "d1", "A login page.")
    r = client.delete(f"/api/images/{image_id}", headers=AUTH)
    assert (r.status_code, r.content) == (204, b"")
    assert_gone(client, image_id)
    assert is_empty(store)
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 404


def test_delete_leaves_other_images_alone(client, store):
    """An identical image shares the cache row, but has its own copy of the description."""
    a = add(store, "A", 0, overview="Same.", overview_key="d1")
    b = add(store, "B", 1, overview="Same.", overview_key="d1")
    cache(store, "d1", "Same.")
    assert client.delete(f"/api/images/{a}", headers=AUTH).status_code == 204
    assert ids(client.get("/api/images", headers=AUTH)) == [b]
    assert client.get(f"/api/images/{b}").json()["overview"] == "Same."
    assert client.get(f"/i/{b}", follow_redirects=False).status_code == 302


@pytest.mark.parametrize("image_id", ["Z" * 22, "not-an-id", "ovh-abc", "idx"])
def test_delete_unknown_or_malformed_is_404(client, store, image_id):
    add(store, "A")
    before = dict(store._table.rows)
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 404
    assert store._table.rows == before


def test_get_and_post_never_delete(client, store):
    image_id = add(store, "A")
    assert client.post(f"/api/images/{image_id}", headers=AUTH).status_code == 405
    assert client.get(f"/api/images/{image_id}", headers=AUTH).status_code == 200


def test_other_sites_get_no_cors_permission(client):
    headers = {
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": "DELETE",
        "Access-Control-Request-Headers": "x-api-key",
    }
    r = client.options("/api/images/" + "A" * 22, headers=headers)
    assert r.status_code == 405
    assert not any(h.startswith("access-control-") for h in r.headers)


STEPS = ["img/", "thumb/", "ovh-d1", "idx", "A" * 22]


@pytest.mark.parametrize("broken", STEPS)
def test_delete_failing_halfway_is_gone_at_once_and_resumes(client, store, caplog, broken):
    image_id = add(store, "A", overview="A login page.", overview_key="d1")
    cache(store, "d1", "A login page.")

    def fail(op, key):
        name = key if isinstance(key, str) else key[0]
        if op == "delete" and name.startswith(broken):
            raise ConnectionError(f"url: /{image_id}")

    store._table.before = store._container.before = fail
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 503
    assert image_id not in caplog.text
    assert_gone(client, image_id)
    tombstone = store._table.rows[(image_id, "meta")]
    assert tombstone["status"] == "deleting" and "overview" not in tombstone
    listed = client.get("/api/images", headers=AUTH).json()["items"]
    if broken == STEPS[-1]:
        assert listed == []  # the index row is already gone
    else:  # the owner can see it and retry
        (item,) = listed
        assert (item["status"], item["overview"], item["thumbnail_url"]) == ("deleting", None, None)

    store._table.before = store._container.before = lambda op, key: None
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 204
    assert is_empty(store)


def test_nothing_is_deleted_if_marking_fails(client, store):
    image_id = add(store, "A")

    def fail(op, key):
        if op == "update":
            raise ConnectionError

    store._table.before = fail
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 503
    assert client.get(f"/api/images/{image_id}").status_code == 200
    assert f"img/{image_id}" in store._container.blobs


# --- the worker race --------------------------------------------------------------


def worker_backend(store: AzureStore) -> AzureBackend:
    backend = AzureBackend.__new__(AzureBackend)  # skip __init__: no Azure clients
    backend._table, backend._container = store._table, store._container
    backend._merge = UpdateMode.MERGE
    return backend


class DescribeModel:
    calls = 0

    def describe(self, image_png) -> Overview:
        self.calls += 1
        return Overview("A login page.", 1, 1)


def real_png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 20)).save(out, format="PNG")
    return out.getvalue()


def run_job(store: AzureStore, image_id: str) -> tuple[list[str], int]:
    """Deliver the job until it leaves the queue, as the queue would."""
    backend, done = worker_backend(store), []
    backend.delete = done.append
    metrics, model = WorkerMetrics(CollectorRegistry()), DescribeModel()
    step = OverviewStep(model, backend, metrics, model_name="m")
    outcomes = []
    for attempt in range(1, 5):
        job = Job(image_id, attempt, None)
        outcomes.append(handle(job, backend, ThumbnailProcessor(), metrics, step))
        if done:
            return outcomes, model.calls
    raise AssertionError(outcomes)


def test_marking_keeps_a_key_the_worker_writes_at_the_same_moment(store):
    image_id = add(store, "A")
    backend, fired = worker_backend(store), []

    def worker_writes_first(op, key):
        if op == "update" and not fired:
            fired.append(op)
            backend.update_record(image_id, {"overview_key": "d1"})

    store._table.before = worker_writes_first
    assert store.mark_deleting(image_id).overview_key == "d1"


def test_worker_stores_the_cache_key_so_a_delete_finds_the_text(client, store):
    image_id = upload(client, real_png()).json()["id"]
    assert run_job(store, image_id) == (["done"], 1)
    assert any(key[0].startswith("ovh-") for key in store._table.rows)
    assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 204
    assert is_empty(store)


JOB_STORAGE_CALLS = 9  # check, download, thumbnail, read + write, cache read + write, read + write


def test_the_race_below_covers_every_storage_call_of_a_job(client, store):
    image_id = upload(client, real_png()).json()["id"]
    calls = []
    store._table.before = store._container.before = lambda op, key: calls.append(op)
    run_job(store, image_id)
    assert len(calls) == JOB_STORAGE_CALLS


@pytest.mark.parametrize("partial", [False, True], ids=["whole-delete", "only-marked"])
@pytest.mark.parametrize("at", range(JOB_STORAGE_CALLS))
def test_delete_at_any_moment_of_a_job_leaves_nothing_behind(client, store, at, partial):
    image_id = upload(client, real_png()).json()["id"]
    calls = itertools.count()
    deleted = []

    def hook(op, key):
        if not deleted and next(calls) == at:
            deleted.append(1)
            if partial:
                store.mark_deleting(image_id)
            else:
                assert history.delete_image(store, image_id)

    store._table.before = store._container.before = hook
    outcomes, _ = run_job(store, image_id)
    assert deleted and outcomes[-1] == "dropped"
    assert_gone(client, image_id)
    if partial:
        assert store._table.rows[(image_id, "meta")]["status"] == "deleting"
        assert client.delete(f"/api/images/{image_id}", headers=AUTH).status_code == 204
    assert is_empty(store)


def test_deleted_image_is_never_sent_to_the_model(store):
    image_id = add(store, "A")
    history.delete_image(store, image_id)
    assert run_job(store, image_id) == (["dropped"], 0)
    assert is_empty(store)


# --- backfill ---------------------------------------------------------------------


def test_backfill_is_dry_by_default_then_idempotent(client, store, monkeypatch, capsys):
    old = add(store, "A", 0, index=False, overview="A login page.")
    same_text = add(store, "B", 1, index=False, overview="Twice.")
    new = add(store, "C", 2, overview="Known.", overview_key="d9")
    for digest, text in (("d1", "A login page."), ("d2", "Twice."), ("d3", "Twice.")):
        cache(store, digest, text)
    before = dict(store._table.rows)

    monkeypatch.setattr(backfill_index, "AzureStore", lambda settings: store)
    monkeypatch.setattr(backfill_index.Settings, "from_env", classmethod(lambda cls: None))
    monkeypatch.setattr("sys.argv", ["backfill_index"])
    backfill_index.main()
    printed = capsys.readouterr().out
    assert "dry run" in printed and "index_missing: 2" in printed
    assert old not in printed and store._table.rows == before

    monkeypatch.setattr("sys.argv", ["backfill_index", "--apply"])
    backfill_index.main()
    assert ids(client.get("/api/images", headers=AUTH)) == [new, same_text, old]
    assert store.get_record(old).overview_key == "d1"
    assert store.get_record(same_text).overview_key is None  # ambiguous: left alone

    after = dict(store._table.rows)
    counts = backfill(store, apply=True)
    assert store._table.rows == after
    assert counts["index_missing"] == counts["overview_key_missing"] == 0
    assert counts["overview_key_unknown"] == 1


def test_backfill_never_touches_a_deleting_record(store):
    image_id = add(store, "A", overview="x")
    store.mark_deleting(image_id)
    before = dict(store._table.rows)
    store.link_overview(image_id, "d1")
    assert store._table.rows == before


def test_backfill_removes_old_index_rows_without_a_record(client, store):
    live, half = add(store, "A", 0), add(store, "B", 1)
    store.mark_deleting(half)  # its row stays, so the owner can finish the delete
    orphan = index_row_key("C" * 22, "2026-01-01T00:00:00+00:00")
    recent = index_row_key("D" * 22, datetime.now(UTC).isoformat())
    store.add_index(orphan)
    store.add_index(recent)
    before = dict(store._table.rows)
    assert backfill(store)["index_orphaned"] == 1
    assert store._table.rows == before
    backfill(store, apply=True)
    assert set(before) - set(store._table.rows) == {("idx", orphan)}
    assert ids(client.get("/api/images", headers=AUTH)) == [half, live]
    assert backfill(store)["index_orphaned"] == 0


def test_backfill_looks_again_before_removing_an_index_row(store, monkeypatch):
    """The record appears after the scan: its index row stays."""
    old = "2026-01-01T00:00:00+00:00"
    store.add_index(index_row_key("A" * 22, old))
    rows = list(store.scan())
    store.create_record(ImageRecord("A" * 22, "pending", "image/png", 1, old))
    monkeypatch.setattr(store, "scan", lambda: iter(rows))
    before = dict(store._table.rows)
    assert backfill(store, apply=True)["index_orphaned"] == 1
    assert store._table.rows == before


@pytest.mark.parametrize("row_key", ["junk", "x" * 13 + "_" + "C" * 22, "1_" + "C" * 22, "_"])
def test_backfill_skips_an_unreadable_index_row(client, store, row_key):
    image_id = add(store, "A", index=False)
    store.add_index(row_key)
    counts = backfill(store, apply=True)
    assert (counts["unreadable"], counts["index_orphaned"], counts["failed"]) == (1, 0, 0)
    assert ("idx", row_key) in store._table.rows
    assert image_id in ids(client.get("/api/images", headers=AUTH))


def test_backfill_counts_failed_writes_and_goes_on(store):
    add(store, "A", 0, index=False)
    add(store, "B", 1, index=False)

    def fail_once(op, key):
        if op == "upsert":
            store._table.before = lambda op, key: None
            raise ConnectionError(f"url: {key}")

    store._table.before = fail_once
    counts = backfill(store, apply=True)
    assert (counts["index_missing"], counts["failed"]) == (2, 1)
    assert backfill(store)["index_missing"] == 1


# --- the real SDK: headers, filters and error mapping ---------------------------------


class CannedTransport(HttpTransport):
    """Answers the real SDK client with fixed responses and records the requests."""

    def __init__(self, answers) -> None:
        self.answers, self.requests, self.options = list(answers), [], []

    def send(self, request, **kwargs):
        import requests
        from azure.core.pipeline.transport import RequestsTransportResponse

        self.requests.append(request)
        self.options.append(kwargs)
        status, body, headers = self.answers.pop(0)
        raw = requests.Response()
        raw.status_code = status
        raw.headers.update({"Content-Type": "application/json"} | headers)
        raw._content = json.dumps(body).encode() if body is not None else b""
        return RequestsTransportResponse(request, raw)

    def open(self) -> None: ...
    def close(self) -> None: ...
    def __exit__(self, *args) -> None: ...


def sdk_error(status: int, code: str):
    body = {"odata.error": {"code": code, "message": {"lang": "en", "value": code}}}
    return status, body, {"x-ms-error-code": code}


def sdk_table(*answers) -> tuple[TableClient, CannedTransport]:
    transport = CannedTransport(answers)
    table = TableClient(
        "https://acct.table.core.windows.net",
        "images",
        credential=AzureNamedKeyCredential("acct", FAKE_KEY),
        transport=transport,
    )
    return table, transport


ETAG = "W/\"datetime'1'\""


def meta_row(status: str):
    body = {"odata.etag": ETAG, "PartitionKey": "A" * 22, "RowKey": "meta", "status": status}
    body |= {"content_type": "image/png", "size": 1, "created_at": T0.isoformat()}
    return 200, body, {"etag": ETAG}


CONFLICT = sdk_error(412, "UpdateConditionNotSatisfied")
MISSING = sdk_error(404, "ResourceNotFound")
UPDATED = (204, None, {"etag": 'W/"2"'})


def test_sdk_conflict_is_retried_by_the_delete(store):
    store._table, transport = sdk_table(meta_row("ready"), CONFLICT, meta_row("ready"), UPDATED)
    assert store.mark_deleting("A" * 22).status == "deleting"
    put = transport.requests[-1]
    assert put.method == "PUT" and put.headers["If-Match"] == ETAG


def test_sdk_conflict_shows_the_worker_the_tombstone(store):
    store._table, transport = sdk_table(meta_row("ready"), CONFLICT, meta_row("deleting"))
    with pytest.raises(ImageDeletedError):
        worker_backend(store).update_record("A" * 22, {"status": "ready"})
    assert transport.requests[1].headers["If-Match"] == ETAG


def test_sdk_missing_rows(store):
    store._table, _ = sdk_table(MISSING, MISSING, MISSING, sdk_error(404, "TableNotFound"))
    assert store.mark_deleting("A" * 22) is None
    store.delete_index("x")  # no error
    backend = worker_backend(store)
    with pytest.raises(ImageDeletedError):
        backend.check_live("A" * 22)
    with pytest.raises(ResourceNotFoundError):
        backend.check_live("A" * 22)


def test_sdk_listing_sends_the_filter_and_page_size(store):
    store._table, transport = sdk_table((200, {"value": []}, {}))
    assert list(store.list_index("1234567890123~", 21)) == []
    query = parse_qs(urlsplit(transport.requests[0].url).query)
    assert query["$filter"] == ["PartitionKey eq 'idx' and RowKey gt '1234567890123~'"]
    assert query["$top"] == ["21"]


def test_sdk_index_write_is_one_bounded_attempt(store):
    store._table, transport = sdk_table(UPDATED)
    store.add_index("k")
    assert transport.requests[0].method == "PUT"
    assert transport.options[0]["connection_timeout"] == INDEX_TIMEOUT
    assert transport.options[0]["read_timeout"] == INDEX_TIMEOUT

    # With any retry left, the SDK would sleep for the whole Retry-After here.
    status, body, headers = sdk_error(503, "ServerBusy")
    store._table, transport = sdk_table((status, body, headers | {"Retry-After": "60"}))
    start = time.monotonic()
    with pytest.raises(HttpResponseError):
        store.add_index("k")
    assert len(transport.requests) == 1 and time.monotonic() - start < 1


def test_sdk_index_write_gives_up_on_a_silent_server(store):
    """Real transport, against a local port that accepts connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        store._table = TableClient(
            f"http://127.0.0.1:{server.getsockname()[1]}/acct",
            "images",
            credential=AzureNamedKeyCredential("acct", FAKE_KEY),
        )
        start = time.monotonic()
        with pytest.raises(ServiceResponseError):
            store.add_index("k")
        elapsed = time.monotonic() - start
    assert INDEX_TIMEOUT * 0.9 < elapsed < 2 * INDEX_TIMEOUT


def test_signed_urls_forbid_caching(store):
    assert parse_qs(urlsplit(store.sign_read_url("img/a")).query)["rscc"] == ["no-store"]
