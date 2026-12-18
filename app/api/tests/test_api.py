"""Route tests against an in-memory store: behaviour, auth and validation."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import CollectorRegistry

from gyazo_api import tracing
from gyazo_api.config import Settings
from gyazo_api.images import ID_LENGTH, is_valid_id, new_image_id, sniff_image_type
from gyazo_api.main import create_app
from gyazo_api.metrics import (
    STATIC,
    HttpMetrics,
    MetricsMiddleware,
    route_label,
    start_metrics_server,
    status_class,
)
from gyazo_api.storage import ImageRecord, job_message

KEY = "fake" * 5  # obviously fake, low entropy: not a secret (and gitleaks agrees)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32


class FakeStore:
    def __init__(self) -> None:
        self.blobs: dict[str, tuple[bytes, str]] = {}
        self.records: dict[str, ImageRecord] = {}
        self.queue: list[str] = []
        self.index: list[str] = []
        self.healthy = True
        self.signing_works = True

    def put_image(self, name: str, data: bytes, content_type: str) -> None:
        self.blobs[name] = (data, content_type)

    def create_record(self, record: ImageRecord) -> None:
        self.records[record.id] = record

    def add_index(self, row_key: str) -> None:
        self.index.append(row_key)

    def get_record(self, image_id: str) -> ImageRecord | None:
        return self.records.get(image_id)

    def enqueue(self, image_id: str) -> None:
        self.queue.append(json.dumps({"id": image_id}))

    def sign_read_url(self, name: str) -> str:
        if not self.signing_works:
            raise RuntimeError("Entra token endpoint unreachable")
        return f"http://storage.test/images/{name}?sig=fake"

    def ping(self) -> None:
        if not self.healthy:
            raise RuntimeError("storage down")


def make_settings(**overrides) -> Settings:
    base = dict(
        auth_mode="key",
        account_name="devstoreaccount1",
        blob_endpoint="http://azurite:10000/devstoreaccount1",
        blob_public_endpoint="http://localhost:10000/devstoreaccount1",
        queue_endpoint="http://azurite:10001/devstoreaccount1",
        table_endpoint="http://azurite:10002/devstoreaccount1",
        account_key="unused",
        container="images",
        queue="image-jobs",
        table="images",
        owner_api_key=KEY,
        public_base_url="http://localhost:8000",
        max_upload_bytes=1024,
        sas_ttl_seconds=300,
        ensure_resources=False,
        static_dir=None,
    )
    return Settings(**(base | overrides))


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def client(store: FakeStore) -> TestClient:
    return TestClient(create_app(make_settings(), store))


def upload(client: TestClient, data: bytes, key: str | None = KEY, name: str = "x.png"):
    headers = {"X-API-Key": key} if key is not None else {}
    return client.post("/upload", files={"file": (name, data)}, headers=headers)


# --- pure helpers ---------------------------------------------------------------


def test_ids_are_22_char_base62_and_unique():
    ids = {new_image_id() for _ in range(1000)}
    assert len(ids) == 1000
    assert all(len(i) == ID_LENGTH and is_valid_id(i) for i in ids)


@pytest.mark.parametrize("bad", ["", "short", "a" * 21, "a" * 23, "../../etc/passwd" + "a" * 6])
def test_invalid_ids_rejected(bad):
    assert not is_valid_id(bad)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (GIF, "image/gif"),
        (b"GIF87a" + b"\x00" * 10, "image/gif"),
        (WEBP, "image/webp"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", None),  # RIFF but not WebP
        (b"<svg xmlns=", None),  # SVG can carry script: never accepted
        (b"", None),
    ],
)
def test_sniff_image_type(data, expected):
    assert sniff_image_type(data) == expected


# --- upload ----------------------------------------------------------------------


@pytest.mark.parametrize(("data", "ctype"), [(PNG, "image/png"), (WEBP, "image/webp")])
def test_upload_stores_blob_record_and_job(client, store, data, ctype):
    r = upload(client, data)
    assert r.status_code == 201
    body = r.json()
    image_id = body["id"]
    assert is_valid_id(image_id)
    assert body["url"] == f"http://localhost:8000/i/{image_id}"  # scripts and ShareX rely on it
    assert body["page_url"] == f"http://localhost:8000/v/{image_id}"
    assert store.blobs[f"img/{image_id}"] == (data, ctype)
    rec = store.records[image_id]
    assert (rec.status, rec.content_type, rec.size) == ("pending", ctype, len(data))
    assert json.loads(store.queue[0]) == {"id": image_id}


def test_upload_ignores_client_filename_and_type(client, store):
    r = client.post(
        "/upload",
        files={"file": ("evil.html", PNG, "text/html")},
        headers={"X-API-Key": KEY},
    )
    assert r.status_code == 201
    assert store.records[r.json()["id"]].content_type == "image/png"


@pytest.mark.parametrize("key", [None, "", "wrong", KEY + "x"])
def test_upload_requires_owner_key(client, store, key):
    r = upload(client, PNG, key=key)
    assert r.status_code == 401
    assert not store.blobs and not store.queue


def test_upload_rejects_non_images(client, store):
    r = upload(client, b"%PDF-1.7 not an image", name="x.png")
    assert r.status_code == 415
    assert not store.blobs


def test_upload_rejects_oversize(client, store):
    r = upload(client, PNG + b"\x00" * 2048)
    assert r.status_code == 413
    assert not store.blobs


def test_upload_at_exact_limit_is_accepted(client):
    assert upload(client, PNG + b"\x00" * (1024 - len(PNG))).status_code == 201


# --- view / status ---------------------------------------------------------------


def test_view_redirects_to_signed_url_without_caching(client):
    image_id = upload(client, PNG).json()["id"]
    r = client.get(f"/i/{image_id}", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == f"http://storage.test/images/img/{image_id}?sig=fake"
    assert r.headers["cache-control"] == "no-store"


def test_view_needs_no_key(client):
    image_id = upload(client, PNG).json()["id"]
    assert client.get(f"/i/{image_id}", follow_redirects=False).status_code == 302


@pytest.mark.parametrize("image_id", ["A" * 22, "not-an-id", "a" * 40])
def test_view_unknown_or_malformed_is_404(client, image_id):
    assert client.get(f"/i/{image_id}", follow_redirects=False).status_code == 404


# --- image page /v/<id> (D-047) ----------------------------------------------------

PAGE = "<!doctype html><title>ui</title>"


@pytest.fixture
def web_dir(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text(PAGE)
    return tmp_path


@pytest.fixture
def web_client(store: FakeStore, web_dir: Path) -> TestClient:
    return TestClient(create_app(make_settings(static_dir=web_dir), store))


def assert_page_headers(r):
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-robots-tag"] == "noindex"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe" not in csp


def test_image_page_is_public_html(web_client):
    image_id = upload(web_client, PNG).json()["id"]
    r = web_client.get(f"/v/{image_id}")  # no key
    assert (r.status_code, r.text) == (200, PAGE)
    assert r.headers["content-type"].startswith("text/html")
    assert_page_headers(r)
    head = web_client.head(f"/v/{image_id}")
    assert (head.status_code, head.content) == (200, b"")


@pytest.mark.parametrize("image_id", ["A" * 22, "not-an-id", "a" * 40, "ovh-abc"])
def test_image_page_unknown_or_malformed_is_404_with_the_same_page(web_client, image_id):
    r = web_client.get(f"/v/{image_id}")
    assert (r.status_code, r.text) == (404, PAGE)
    assert_page_headers(r)


def test_image_page_malformed_id_never_reaches_storage(web_client, store, monkeypatch):
    def must_not_run(image_id):
        raise AssertionError("looked up a malformed ID")

    monkeypatch.setattr(store, "get_record", must_not_run)
    assert web_client.get("/v/not-an-id").status_code == 404


def test_image_page_storage_failure_is_503_and_logs_no_id(web_client, store, monkeypatch, caplog):
    image_id = "A1b2C3d4E5f6G7h8I9j0Kl"

    def down(image_id):
        raise RuntimeError(f"Max retries exceeded with url: /images/{image_id}")

    monkeypatch.setattr(store, "get_record", down)
    with caplog.at_level("INFO", logger="gyazo_api"):
        r = web_client.get(f"/v/{image_id}")
    assert (r.status_code, r.json()) == (503, {"detail": "storage temporarily unavailable"})
    assert_page_headers(r)
    assert "image page lookup failed: RuntimeError" in caplog.text
    assert image_id not in caplog.text


def test_image_page_metrics_use_the_template(store, registry, web_dir):
    settings = make_settings(static_dir=web_dir)
    c = TestClient(create_app(settings, store, metrics=HttpMetrics(registry)))
    c.get("/v/" + "A" * 22)
    assert requests_count(registry, "GET", "/v/{image_id}", "4xx") == 1
    assert route_labels(registry) == {"/v/{image_id}"}


def test_status_has_both_links(client):
    image_id = upload(client, PNG).json()["id"]
    body = client.get(f"/api/images/{image_id}").json()
    assert body["url"] == f"http://localhost:8000/i/{image_id}"
    assert body["page_url"] == f"http://localhost:8000/v/{image_id}"


def test_status_pending_then_ready_with_thumbnail(client, store):
    image_id = upload(client, PNG).json()["id"]
    body = client.get(f"/api/images/{image_id}").json()
    assert body["status"] == "pending" and body["thumbnail_url"] is None
    rec = store.records[image_id]
    rec.status, rec.width, rec.height, rec.thumb_blob = "ready", 10, 20, f"thumb/{image_id}.webp"
    body = client.get(f"/api/images/{image_id}").json()
    assert (body["status"], body["width"], body["height"]) == ("ready", 10, 20)
    assert body["thumbnail_url"].endswith(f"thumb/{image_id}.webp?sig=fake")


def test_status_unknown_is_404(client):
    assert client.get("/api/images/" + "B" * 22).status_code == 404


# --- health, headers, static -----------------------------------------------------


def test_health_and_readiness(client, store):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").status_code == 200
    store.healthy = False
    assert client.get("/readyz").status_code == 503
    assert client.get("/healthz").status_code == 200  # liveness ignores dependencies


def test_security_headers_on_every_response(client):
    r = client.get("/healthz")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert "img-src 'self' http://localhost:10000;" in csp  # no blob:/data:
    assert "frame-ancestors 'none'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"


def test_no_api_docs_exposed(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_serves_static_ui_without_shadowing_api(store, tmp_path: Path):
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    c = TestClient(create_app(make_settings(static_dir=tmp_path), store))
    assert "<title>ui</title>" in c.get("/").text
    assert c.get("/healthz").json() == {"status": "ok"}


def test_settings_reject_long_sas_ttl(monkeypatch):
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "acct")
    monkeypatch.setenv("OWNER_API_KEY", "k" * 16)
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://x")
    monkeypatch.setenv("SAS_TTL_SECONDS", "3600")
    with pytest.raises(RuntimeError, match="SAS_TTL_SECONDS"):
        Settings.from_env()


def test_settings_owner_key_file_wins(monkeypatch, tmp_path: Path):
    keyfile = tmp_path / "owner-key"
    keyfile.write_text("from-file-0123456789\n")
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "acct")
    monkeypatch.setenv("OWNER_API_KEY", "from-env")
    monkeypatch.setenv("OWNER_API_KEY_FILE", str(keyfile))
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://x/")
    s = Settings.from_env()
    assert s.owner_api_key == "from-file-0123456789"
    assert s.public_base_url == "http://x"
    assert s.auth_mode == "entra" and s.account_key is None  # safe default


def test_signed_url_shape_key_mode():
    """Real SAS generation (no network): read-only, ≤5 min, public endpoint host."""
    from gyazo_api.storage import AzureStore

    # Azurite's documented public dev key; not a secret.
    azurite_key = (
        "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
    )
    s = make_settings(account_key=azurite_key)
    url = AzureStore(s).sign_read_url("img/abc")
    parts = urlsplit(url)
    assert url.startswith("http://localhost:10000/devstoreaccount1/images/img/abc?")
    q = parse_qs(parts.query)
    assert q["sp"] == ["r"]
    assert "se" in q and "sig" in q


# --- review fixes: early upload guard, signing failures, key length, entra signer -----


def test_upload_guard_rejects_before_reading_body(client, store):
    """Key and size are checked from headers alone, before multipart parsing spools it."""
    big = {
        "content-length": str(10 * 1024 * 1024),
        "content-type": "multipart/form-data; boundary=x",
    }
    r = client.post("/upload", content=b"", headers=big)
    assert r.status_code == 401  # no key: rejected before size is even considered
    r = client.post("/upload", content=b"", headers=big | {"X-API-Key": KEY})
    assert r.status_code == 413
    assert r.headers["content-security-policy"]  # early responses keep security headers
    assert not store.blobs


def test_upload_guard_requires_content_length(client):
    def chunks():
        yield PNG

    r = client.post("/upload", content=chunks(), headers={"X-API-Key": KEY})
    assert r.status_code == 411


def test_401_does_not_echo_the_key(client):
    r = upload(client, PNG, key="wrong" * 4)
    assert KEY not in r.text and "wrong" * 4 not in r.text
    assert KEY not in str(r.headers)


def test_unknown_and_malformed_ids_look_identical(client):
    a = client.get("/i/" + "A" * 22, follow_redirects=False)
    b = client.get("/i/not-an-id", follow_redirects=False)
    assert (a.status_code, a.json()) == (b.status_code, b.json()) == (404, {"detail": "not found"})


def test_signing_failure_is_503_not_500(client, store):
    image_id = upload(client, PNG).json()["id"]
    store.signing_works = False
    assert client.get(f"/i/{image_id}", follow_redirects=False).status_code == 503
    store.records[image_id].thumb_blob = "thumb/x.webp"
    assert client.get(f"/api/images/{image_id}").status_code == 503


@pytest.mark.parametrize("key", ["", "short", "x" * 15])
def test_settings_reject_weak_owner_key(monkeypatch, key):
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "acct")
    monkeypatch.setenv("OWNER_API_KEY", key)
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://x")
    with pytest.raises(RuntimeError):
        Settings.from_env()


class StubBlobService:
    """Stands in for BlobServiceClient.get_user_delegation_key (Entra path, D-019)."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def get_user_delegation_key(self, start, expiry):
        from azure.storage.blob import UserDelegationKey

        self.calls.append((start, expiry))
        k = UserDelegationKey()
        k.signed_oid = "11111111-1111-1111-1111-111111111111"
        k.signed_tid = "22222222-2222-2222-2222-222222222222"
        k.signed_start = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        k.signed_expiry = expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
        k.signed_service = "b"
        k.signed_version = "2025-01-05"
        k.value = "c2VjcmV0LWtleS1ieXRlcy1mb3ItdGVzdHM="  # base64 test bytes
        return k


def entra_store():
    from gyazo_api.storage import AzureStore

    s = make_settings(
        auth_mode="entra",
        account_key=None,
        account_name="stacct",
        blob_endpoint="https://stacct.blob.core.windows.net",
        blob_public_endpoint="https://stacct.blob.core.windows.net",
    )
    store = AzureStore.__new__(AzureStore)  # skip __init__: no real credential or clients
    import threading
    from datetime import UTC, datetime

    store._s = s
    store._blob_svc = StubBlobService()
    store._udk = None
    store._udk_expiry = datetime.min.replace(tzinfo=UTC)
    store._udk_lock = threading.Lock()
    return store


def test_entra_signing_uses_delegation_key_and_caches_it():
    store = entra_store()
    urls = [store.sign_read_url(f"img/{i}") for i in range(5)]
    assert len(store._blob_svc.calls) == 1  # one key fetch signs many URLs
    q = parse_qs(urlsplit(urls[0]).query)
    assert urls[0].startswith("https://stacct.blob.core.windows.net/images/img/0?")
    assert q["sp"] == ["r"]
    assert q["skoid"] == ["11111111-1111-1111-1111-111111111111"]  # user-delegation SAS
    assert q["sktid"] == ["22222222-2222-2222-2222-222222222222"]
    start, expiry = store._blob_svc.calls[0]
    assert (expiry - start).total_seconds() <= 2 * 3600


def test_entra_key_refreshed_before_expiry():
    from datetime import UTC, datetime, timedelta

    store = entra_store()
    store.sign_read_url("img/a")
    store._udk_expiry = datetime.now(UTC) + timedelta(minutes=9)  # inside the 10-min margin
    store.sign_read_url("img/b")
    assert len(store._blob_svc.calls) == 2


def test_entra_sas_never_outlives_ttl():
    from datetime import UTC, datetime

    store = entra_store()
    q = parse_qs(urlsplit(store.sign_read_url("img/a")).query)
    se = datetime.strptime(q["se"][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert (se - datetime.now(UTC)).total_seconds() <= 300


def test_queue_messages_are_really_base64_encoded():
    """Regression: QueueServiceClient.get_queue_client() dropped the encode policy, so
    "pinned base64" was silently plain text. Check what actually goes on the wire."""
    import base64
    import json as _json

    from azure.storage.queue import TextBase64EncodePolicy

    from gyazo_api.storage import AzureStore

    store = AzureStore(make_settings(account_key="dGVzdA=="))
    policy = store._queue._message_encode_policy
    assert isinstance(policy, TextBase64EncodePolicy)
    policy.configure(require_encryption=False, key_encryption_key=None, resolver=None)
    wire = policy('{"id": "A1b2C3d4E5f6G7h8I9j0Kl"}')
    assert _json.loads(base64.b64decode(wire)) == {"id": "A1b2C3d4E5f6G7h8I9j0Kl"}


# --- metrics (RED) ---------------------------------------------------------------
# Each test gets its own registry, so counts never leak between tests.


@pytest.fixture
def registry() -> CollectorRegistry:
    return CollectorRegistry()


@pytest.fixture
def mclient(store: FakeStore, registry: CollectorRegistry) -> TestClient:
    app = create_app(make_settings(), store, metrics=HttpMetrics(registry))
    return TestClient(app, raise_server_exceptions=False)


def requests_count(registry, method, route, status_cls) -> float | None:
    return registry.get_sample_value(
        "http_requests_total", {"method": method, "route": route, "status_class": status_cls}
    )


def route_labels(registry) -> set[str]:
    return {
        s.labels["route"]
        for metric in registry.collect()
        for s in metric.samples
        if "route" in s.labels
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "2xx"),
        (201, "2xx"),
        (302, "3xx"),
        (404, "4xx"),
        (413, "4xx"),
        (503, "5xx"),
        (0, "5xx"),
    ],
)
def test_status_class(status, expected):
    assert status_class(status) == expected


def test_metrics_route_label_is_the_template_not_the_id(mclient, store, registry):
    image_id = upload(mclient, PNG).json()["id"]
    assert mclient.get(f"/i/{image_id}", follow_redirects=False).status_code == 302
    assert mclient.get(f"/api/images/{image_id}").status_code == 200
    assert requests_count(registry, "GET", "/i/{image_id}", "3xx") == 1
    assert requests_count(registry, "GET", "/api/images/{image_id}", "2xx") == 1
    assert requests_count(registry, "POST", "/upload", "2xx") == 1
    assert not any(image_id in label for label in route_labels(registry))


def test_metrics_unknown_path_is_unmatched(mclient, registry):
    for path in ("/wp-login.php", "/.env", "/a/b/c"):
        assert mclient.get(path).status_code == 404
    assert requests_count(registry, "GET", "unmatched", "4xx") == 3
    assert route_labels(registry) == {"unmatched"}  # scanners can't add label values


def test_metrics_404_on_known_route_keeps_the_template(mclient, registry):
    mclient.get("/i/" + "A" * 22)
    assert requests_count(registry, "GET", "/i/{image_id}", "4xx") == 1


def test_metrics_upload_guard_rejections_are_labelled(mclient, registry):
    # upload_guard answers before routing; the route label must still be /upload.
    assert upload(mclient, PNG, key="wrong" * 4).status_code == 401
    assert requests_count(registry, "POST", "/upload", "4xx") == 1


def test_metrics_unhandled_exception_counts_as_5xx(store, registry):
    def boom(image_id):
        raise RuntimeError("table down")

    store.get_record = boom
    app = create_app(make_settings(), store, metrics=HttpMetrics(registry))
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get("/api/images/" + "A" * 22).status_code == 500
    assert requests_count(registry, "GET", "/api/images/{image_id}", "5xx") == 1


def test_metrics_exception_is_reraised(store, registry):
    def boom(image_id):
        raise RuntimeError("table down")

    store.get_record = boom
    c = TestClient(create_app(make_settings(), store, metrics=HttpMetrics(registry)))
    with pytest.raises(RuntimeError, match="table down"):
        c.get("/api/images/" + "A" * 22)
    assert requests_count(registry, "GET", "/api/images/{image_id}", "5xx") == 1


def test_metrics_histogram_observes_duration(mclient, registry):
    mclient.get("/api/images/" + "A" * 22)
    labels = {"method": "GET", "route": "/api/images/{image_id}"}
    assert registry.get_sample_value("http_request_duration_seconds_count", labels) == 1
    assert registry.get_sample_value("http_request_duration_seconds_sum", labels) >= 0
    assert (
        registry.get_sample_value("http_request_duration_seconds_bucket", labels | {"le": "10.0"})
        == 1
    )


def test_metrics_probes_are_excluded(mclient, registry):
    mclient.get("/healthz")
    mclient.get("/readyz")
    assert route_labels(registry) == set()


def test_metrics_unknown_method_is_bucketed(mclient, registry):
    mclient.request("BREW", "/api/images/" + "A" * 22)
    assert requests_count(registry, "other", "/api/images/{image_id}", "4xx") == 1


def test_metrics_static_ui_is_one_label(store, registry, tmp_path: Path):
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    app = create_app(make_settings(static_dir=tmp_path), store, metrics=HttpMetrics(registry))
    c = TestClient(app)
    c.get("/")
    c.get("/assets/missing-" + "x" * 30 + ".js")
    assert route_labels(registry) == {"static"}


def test_route_label_mount_is_static_never_empty():
    from starlette.routing import Mount, Route

    async def app(scope, receive, send):  # pragma: no cover - never called
        pass

    root_mount = Mount("/", app=app)
    assert root_mount.path == ""  # the case that used to leak an empty label
    scope = {"type": "http", "path": "/x", "method": "GET", "route": root_mount}
    assert route_label(scope, []) == STATIC
    # A route object with an empty path falls back to template matching, not "".
    scope["route"] = SimpleNamespace(path="")
    assert route_label(scope, [Route("/x", app)]) == "/x"
    assert route_label(scope, []) == "unmatched"


def test_metrics_client_disconnect_is_4xx_not_5xx(registry):
    """CancelledError before the response starts = client went away: 499 -> 4xx, re-raised."""

    async def app(scope, receive, send):
        raise asyncio.CancelledError

    mw = MetricsMiddleware(app, HttpMetrics(registry), routes=[])
    scope = {"type": "http", "method": "GET", "path": "/x"}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(mw(scope, None, None))
    assert requests_count(registry, "GET", "unmatched", "4xx") == 1
    assert requests_count(registry, "GET", "unmatched", "5xx") is None


def test_metrics_cancel_after_response_start_keeps_status(registry):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise asyncio.CancelledError

    async def send(message):
        pass

    mw = MetricsMiddleware(app, HttpMetrics(registry), routes=[])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(mw({"type": "http", "method": "GET", "path": "/x"}, None, send))
    assert requests_count(registry, "GET", "unmatched", "2xx") == 1


def test_metrics_not_served_on_the_app_port(mclient):
    assert mclient.get("/metrics").status_code == 404


def test_metrics_server_disabled_when_port_is_zero(monkeypatch):
    def must_not_bind(*args, **kwargs):
        raise AssertionError("bound a port")

    monkeypatch.setattr("gyazo_api.metrics.start_http_server", must_not_bind)
    start_metrics_server(0)


def test_settings_metrics_port(monkeypatch):
    monkeypatch.setenv("STORAGE_ACCOUNT_NAME", "acct")
    monkeypatch.setenv("OWNER_API_KEY", "k" * 16)
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://x")
    monkeypatch.delenv("METRICS_PORT", raising=False)
    assert Settings.from_env().metrics_port == 0
    monkeypatch.setenv("METRICS_PORT", "9100")
    assert Settings.from_env().metrics_port == 9100


# --- tracing (D-039) -------------------------------------------------------------
# One SDK tracer provider per process (OTel allows setting the global once); each test
# module adds its own in-memory exporter and clears it per test. No network: the Azure
# Monitor distro's configure function is replaced by a recorder.

# Flags may be 01 or 03 (sampled + W3C level-2 "random trace id").
TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
FAKE_CONN = "InstrumentationKey=00000000-0000-0000-0000-000000000000"
FAKE_CLIENT_ID = "00000000-0000-0000-0000-000000000001"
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
        provider.add_span_processor(SimpleSpanProcessor(_GLOBAL_SPANS))
        _global_installed = True
    _GLOBAL_SPANS.clear()
    return _GLOBAL_SPANS


class RecordingQueue:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_message(self, content: str) -> None:
        self.sent.append(content)


def queue_store():
    from gyazo_api.storage import AzureStore

    store = AzureStore.__new__(AzureStore)  # skip __init__: no Azure clients
    store._s = make_settings()
    store._queue = RecordingQueue()
    return store


def test_enqueue_injects_traceparent_of_the_publish_span(spans):
    store = queue_store()
    image_id = new_image_id()
    with trace.get_tracer("test").start_as_current_span("POST /upload") as request_span:
        store.enqueue(image_id)
    body = json.loads(store._queue.sent[0])
    assert body["id"] == image_id
    match = TRACEPARENT.match(body["trace"]["traceparent"])
    assert match, body
    (publish,) = [s for s in spans.get_finished_spans() if s.name == "queue.publish"]
    assert publish.kind == SpanKind.PRODUCER
    assert publish.parent.span_id == request_span.get_span_context().span_id
    # The carrier is the publish span's own context: the worker becomes its child.
    assert int(match.group(1), 16) == publish.context.trace_id
    assert int(match.group(2), 16) == publish.context.span_id
    assert dict(publish.attributes) == {
        "messaging.system": "azure_storage_queue",
        "messaging.destination.name": "image-jobs",
        "messaging.operation.type": "publish",
    }
    assert image_id not in json.dumps(dict(publish.attributes))


def test_job_message_without_active_span_is_the_old_format():
    assert json.loads(job_message("A1b2C3d4E5f6G7h8I9j0Kl")) == {"id": "A1b2C3d4E5f6G7h8I9j0Kl"}


def test_tracing_is_a_noop_without_connection_string(monkeypatch):
    import azure.monitor.opentelemetry as distro

    def must_not_configure(**kwargs):
        raise AssertionError("configured Azure Monitor without a connection string")

    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.setattr(distro, "configure_azure_monitor", must_not_configure)
    assert tracing.configure_tracing() is False


@pytest.fixture
def distro_calls(monkeypatch) -> list[dict]:
    import azure.monitor.opentelemetry as distro

    calls: list[dict] = []
    monkeypatch.setattr(distro, "configure_azure_monitor", lambda **kw: calls.append(kw))
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", FAKE_CONN)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    for var in tracing.EXPORTERS_FORCED_OFF:  # configure_tracing writes these; keep tests hermetic
        monkeypatch.delenv(var, raising=False)
    return calls


def test_tracing_configures_entra_auth_redaction_and_no_auto_instrumentation(
    monkeypatch, distro_calls
):
    from azure.identity import ManagedIdentityCredential

    monkeypatch.setenv("AZURE_CLIENT_ID", FAKE_CLIENT_ID)
    assert tracing.configure_tracing() is True
    (kw,) = distro_calls
    assert kw["connection_string"] == FAKE_CONN
    assert isinstance(kw["credential"], ManagedIdentityCredential)
    assert kw["resource"].attributes["service.name"] == "gyazo-api"
    assert any(isinstance(p, tracing.RedactingSpanProcessor) for p in kw["span_processors"])
    options = kw["instrumentation_options"]
    for lib in ("azure_sdk", "fastapi", "requests", "urllib", "urllib3", "httpx"):
        assert options[lib] == {"enabled": False}
    assert kw["disable_logging"] and kw["disable_metrics"] and kw["disable_offline_storage"]
    assert kw["enable_live_metrics"] is False
    assert "sampling_ratio" not in kw  # sampling comes from OTEL_TRACES_SAMPLER(_ARG)


def test_tracing_without_client_id_uses_default_credential(monkeypatch, distro_calls):
    from azure.identity import DefaultAzureCredential

    monkeypatch.delenv("AZURE_CLIENT_ID", raising=False)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "gyazo-api-canary")
    tracing.configure_tracing()
    assert isinstance(distro_calls[0]["credential"], DefaultAzureCredential)
    assert distro_calls[0]["resource"].attributes["service.name"] == "gyazo-api-canary"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/i/A1b2C3d4E5f6G7h8I9j0Kl", "/i/{id}"),
        ("http://h:8000/i/A1b2C3d4E5f6G7h8I9j0Kl?sig=x", "http://h:8000/i/{id}"),
        ("/i/not-quite-an-id", "/i/{id}"),
        ("/v/A1b2C3d4E5f6G7h8I9j0Kl?x=1", "/v/{id}"),
        ("http://h:8000/v/not-quite-an-id", "http://h:8000/v/{id}"),
        ("GET /v/{image_id}", "GET /v/{image_id}"),
        ("/api/images/A1b2C3d4E5f6G7h8I9j0Kl", "/api/images/{id}"),
        ("/upload?x=1#frag", "/upload"),
        ("/img/A1b2C3d4E5f6G7h8I9j0Kl", "/img/{id}"),
        ("/assets/index-abc.js", "/assets/index-abc.js"),
        ("GET /i/{image_id}", "GET /i/{image_id}"),  # a template is not an ID
    ],
)
def test_scrub_url(url, expected):
    assert tracing.scrub_url(url) == expected


def test_server_spans_never_carry_ids_queries_keys_or_headers(
    monkeypatch, distro_calls, store, web_dir
):
    """End to end through the real FastAPI instrumentation, with header capture requested
    by env: configure_tracing must strip that, and the processor must redact URLs."""
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", ".*")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE", ".*")
    tracing.configure_tracing()
    assert "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST" not in os.environ

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(distro_calls[0]["span_processors"][0])
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    settings = make_settings(static_dir=web_dir)
    app = create_app(settings, store, metrics=HttpMetrics(CollectorRegistry()))
    tracing.instrument_app(app, tracer_provider=provider)
    client = TestClient(app, raise_server_exceptions=False)

    image_id = client.post("/upload", headers={"X-API-Key": KEY}, files={"file": PNG}).json()["id"]
    assert client.get(f"/i/{image_id}?sig=leak", follow_redirects=False).status_code == 302
    assert client.get(f"/v/{image_id}?sig=leak").status_code == 200
    assert client.get(f"/v/{image_id}x").status_code == 404  # mistyped, still close to an ID
    assert client.get(f"/api/images/{image_id}").status_code == 200
    client.get("/healthz")
    client.get("/readyz")

    finished = exporter.get_finished_spans()
    by_name = {s.name: s for s in finished}
    assert set(by_name) == {
        "POST /upload",
        "GET /i/{image_id}",
        "GET /v/{image_id}",
        "GET /api/images/{image_id}",
    }
    view = by_name["GET /i/{image_id}"]
    assert view.kind == SpanKind.SERVER
    assert view.attributes["http.route"] == "/i/{image_id}"
    assert view.attributes.get("http.target", view.attributes.get("url.path")) == "/i/{id}"
    for span in finished:
        dump = json.dumps({"name": span.name, **dict(span.attributes)}, default=str)
        for secret in (image_id, KEY, "leak", "x-api-key"):
            assert secret.lower() not in dump.lower(), (secret, dump)
        for key in ("client.address", "net.peer.ip", "url.query"):
            assert span.attributes.get(key, tracing.REDACTED) == tracing.REDACTED
        assert not any(k.startswith("http.request.header.") for k in span.attributes)
        assert not any(k.startswith("http.response.header.") for k in span.attributes)


def test_exception_text_never_reaches_spans(monkeypatch, distro_calls, store):
    """azure-core transport errors quote the request URL (the image ID) in their message:
    exception events keep only the type, status descriptions drop the message."""
    from azure.core.exceptions import ServiceRequestError

    tracing.configure_tracing()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(distro_calls[0]["span_processors"][0])
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    leaked: list[str] = []

    def failing_put(name: str, data: bytes, content_type: str) -> None:
        leaked.append(name)
        raise ServiceRequestError(f"Max retries exceeded with url: /images/{name}")

    monkeypatch.setattr(store, "put_image", failing_put)
    app = create_app(make_settings(), store, metrics=HttpMetrics(CollectorRegistry()))
    tracing.instrument_app(app, tracer_provider=provider)
    client = TestClient(app, raise_server_exceptions=False)
    assert (
        client.post("/upload", headers={"X-API-Key": KEY}, files={"file": PNG}).status_code == 500
    )
    (name,) = leaked
    image_id = name.rsplit("/", 1)[-1]

    finished = exporter.get_finished_spans()
    assert finished
    events = [e for s in finished for e in s.events if e.name == "exception"]
    assert events, "the failure should still be recorded"
    for event in events:
        assert dict(event.attributes)["exception.type"] == "ServiceRequestError"
        assert "exception.message" not in event.attributes
        assert "exception.stacktrace" not in event.attributes
    for span in finished:
        dump = json.dumps(
            {
                "status": span.status.description,
                "events": [dict(e.attributes) for e in span.events],
                **dict(span.attributes),
            },
            default=str,
        )
        assert image_id not in dump and "Max retries" not in dump, dump


def test_harden_span_keeps_short_status_labels():
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(tracing.RedactingSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("a") as span:
        span.set_status(Status(StatusCode.ERROR, "poison"))
    with pytest.raises(ValueError), tracer.start_as_current_span("b"):
        raise ValueError("id A1b2C3d4E5f6G7h8I9j0Kl")
    a, b = exporter.get_finished_spans()
    assert a.status.description == "poison"
    assert b.status.status_code == StatusCode.ERROR
    assert b.status.description is None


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


# --- AI overview (M-AI) ---------------------------------------------------------------


def test_status_includes_overview_fields(client, store):
    image_id = upload(client, PNG).json()["id"]
    body = client.get(f"/api/images/{image_id}").json()
    assert body["overview"] is None and body["overview_status"] is None
    rec = store.records[image_id]
    rec.status, rec.overview_status = "ready", "ready"
    rec.overview = "<script>alert(1)</script> A login page."
    body = client.get(f"/api/images/{image_id}").json()
    # Returned verbatim as a JSON string; escaping is the renderer's job (plain text).
    assert body["overview"] == "<script>alert(1)</script> A login page."
    assert body["overview_status"] == "ready"


@pytest.mark.parametrize("key", ["ovh-" + "a" * 64, "ovh-abc"])
def test_overview_cache_rows_are_not_reachable(client, store, key):
    # Cache rows share the images table under "ovh-<sha256>"; the ID check rejects them.
    store.records[key] = ImageRecord(
        id=key, status="ready", content_type="", size=0, created_at="", overview="cached"
    )
    assert client.get(f"/api/images/{key}").status_code == 404


def test_record_from_entity_reads_overview():
    from gyazo_api.storage import record_from_entity

    base = {
        "PartitionKey": "A" * 22,
        "status": "ready",
        "content_type": "image/png",
        "size": 1,
        "created_at": "t",
    }
    assert record_from_entity(base).overview_status is None
    rec = record_from_entity({**base, "overview": "x", "overview_status": "ready"})
    assert (rec.overview, rec.overview_status) == ("x", "ready")
