"""FastAPI app: upload, history and delete (owner key), public short links, image status,
static web UI."""

# No `from __future__ import annotations` here: FastAPI resolves Depends() in
# Annotated hints at runtime, and closures (get_store) are not resolvable from strings.

import hmac
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import history
from .config import Settings
from .images import blob_name, is_valid_id, new_image_id, sniff_image_type
from .metrics import HttpMetrics, MetricsMiddleware, start_metrics_server
from .storage import DELETING, AzureStore, ImageRecord, Store, index_row_key
from .tracing import configure_tracing, instrument_app

log = logging.getLogger("gyazo_api")

_default_metrics: HttpMetrics | None = None


def default_metrics() -> HttpMetrics:
    # Created once per process: the global registry rejects duplicate metric names.
    global _default_metrics
    if _default_metrics is None:
        _default_metrics = HttpMetrics()
    return _default_metrics


def build_csp(blob_public_endpoint: str) -> str:
    # Strict CSP: the owner key lives in localStorage, so no inline or third-party
    # scripts may run (spec). Images come from storage via the SAS redirect.
    from urllib.parse import urlsplit

    parts = urlsplit(blob_public_endpoint)
    storage_origin = f"{parts.scheme}://{parts.netloc}"
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self'",
            f"img-src 'self' {storage_origin}",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


def create_app(settings: Settings, store: Store, metrics: HttpMetrics | None = None) -> FastAPI:
    app = FastAPI(title="gyazo-clone API", docs_url=None, redoc_url=None, openapi_url=None)
    csp = build_csp(settings.blob_public_endpoint)

    def is_owner(key: str | None) -> bool:
        # Constant-time compare: no timing oracle on the key.
        return bool(key) and hmac.compare_digest(key.encode(), settings.owner_api_key.encode())

    # Multipart bodies are parsed (and spooled to disk) before route dependencies run, so the
    # key and size checks for /upload must happen here, before the body is read at all.
    # Registered before security_headers, so these early responses still get the headers.
    body_limit = settings.max_upload_bytes + 64 * 1024  # file cap + multipart overhead

    @app.middleware("http")
    async def upload_guard(request: Request, call_next: Callable):
        if request.method == "POST" and request.url.path == "/upload":
            if not is_owner(request.headers.get("x-api-key")):
                return JSONResponse({"detail": "invalid or missing API key"}, status_code=401)
            length = request.headers.get("content-length")
            if length is None or not length.isdigit():
                return JSONResponse({"detail": "Content-Length required"}, status_code=411)
            if int(length) > body_limit:
                return JSONResponse({"detail": "file too large"}, status_code=413)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Errors too: a cached answer could outlive the image, or hold the owner's list.
        if request.url.path.startswith(("/i/", "/api/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    def get_store() -> Store:
        return store

    def require_owner(x_api_key: Annotated[str | None, Header()] = None) -> None:
        # Defence in depth: upload_guard already checked; this keeps the route safe on its own.
        if not is_owner(x_api_key):
            raise HTTPException(status_code=401, detail="invalid or missing API key")

    def links(image_id: str) -> dict[str, str]:
        return {
            "url": f"{settings.public_base_url}/i/{image_id}",  # the image itself
            "page_url": f"{settings.public_base_url}/v/{image_id}",  # the page around it (D-047)
        }

    def find(s: Store, image_id: str) -> ImageRecord | None:
        """The record for a public route: None if malformed, unknown or being deleted."""
        record = s.get_record(image_id) if is_valid_id(image_id) else None
        return None if record is None or record.status == DELETING else record

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}  # liveness: process is up; no dependencies

    @app.get("/readyz")
    def readyz(s: Annotated[Store, Depends(get_store)]) -> JSONResponse:
        try:
            s.ping()
        except Exception:  # readiness must never crash the probe
            log.exception("readiness check failed")
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.post("/upload", status_code=201, dependencies=[Depends(require_owner)])
    def upload(file: UploadFile, s: Annotated[Store, Depends(get_store)]) -> dict[str, str]:
        # Read at most cap+1 bytes: enough to detect "too large" without buffering more.
        data = file.file.read(settings.max_upload_bytes + 1)
        if len(data) > settings.max_upload_bytes:
            raise HTTPException(status_code=413, detail="file too large")
        content_type = sniff_image_type(data[:16])
        if content_type is None:
            raise HTTPException(status_code=415, detail="only PNG, JPEG, GIF or WebP")
        image_id = new_image_id()
        s.put_image(blob_name(image_id), data, content_type)
        record = ImageRecord(
            id=image_id,
            status="pending",
            content_type=content_type,
            size=len(data),
            created_at=datetime.now(UTC).isoformat(),
        )
        s.create_record(record)
        try:
            s.add_index(index_row_key(image_id, record.created_at))
        except Exception as e:
            # The image is stored and its link works, so the upload succeeds. It is missing
            # from the history until gyazo_api.backfill_index runs. Type only: storage
            # errors quote the row key, i.e. the image ID.
            log.warning("history index write failed: %s", type(e).__name__)
        s.enqueue(image_id)
        log.info("uploaded id=%s type=%s size=%d", image_id, content_type, len(data))
        return {"id": image_id, **links(image_id)}

    def signed(s: Store, name: str) -> str:
        # In Azure, signing needs a user-delegation key from Entra; if that call fails the
        # image isn't gone, the dependency is: 503 (retryable), not a bare 500.
        try:
            return s.sign_read_url(name)
        except Exception as e:
            log.error("could not sign SAS: %s", type(e).__name__)  # the name is the image ID
            raise HTTPException(status_code=503, detail="storage temporarily unavailable") from None

    @app.get("/i/{image_id}")
    def view(image_id: str, s: Annotated[Store, Depends(get_store)]) -> RedirectResponse:
        if find(s, image_id) is None:
            raise HTTPException(status_code=404, detail="not found")
        # Bytes never stream through the API: 302 to a short-lived read-only SAS (D-004).
        return RedirectResponse(
            signed(s, blob_name(image_id)), status_code=302
        )  # no-store: security_headers

    def describe(s: Store, record: ImageRecord) -> dict:
        return {
            "id": record.id,
            "status": record.status,
            "content_type": record.content_type,
            "size": record.size,
            "width": record.width,
            "height": record.height,
            **links(record.id),
            "thumbnail_url": signed(s, record.thumb_blob) if record.thumb_blob else None,
            # Model output: untrusted plain text. The web UI renders it as text, never HTML.
            "overview": record.overview,
            "overview_status": record.overview_status,
        }

    @app.get("/api/images/{image_id}")
    def status(image_id: str, s: Annotated[Store, Depends(get_store)]) -> dict:
        record = find(s, image_id)
        if record is None:
            raise HTTPException(status_code=404, detail="not found")
        return describe(s, record)

    # The owner's routes (D-048). The key check is a route dependency, so it answers 401
    # before the parameters are validated or storage is read. The key travels in a custom
    # header and there is no CORS policy, so another site can't send these requests (CSRF).

    def unavailable(what: str, e: Exception) -> HTTPException:
        log.error("%s failed: %s", what, type(e).__name__)  # the message may quote an ID
        return HTTPException(status_code=503, detail="storage temporarily unavailable")

    @app.get("/api/images", dependencies=[Depends(require_owner)])
    def list_images(
        s: Annotated[Store, Depends(get_store)],
        limit: Annotated[int, Query(ge=1, le=history.MAX_PAGE)] = history.DEFAULT_PAGE,
        cursor: Annotated[str | None, Query(pattern=history.CURSOR_PATTERN)] = None,
    ) -> dict:
        try:
            page = history.list_page(s, limit, cursor)
        except Exception as e:
            raise unavailable("history listing", e) from None
        items = [{**describe(s, r), "created_at": r.created_at} for r in page.records]
        return {"items": items, "next_cursor": page.next_cursor}

    @app.delete("/api/images/{image_id}", status_code=204, dependencies=[Depends(require_owner)])
    def delete_image(image_id: str, s: Annotated[Store, Depends(get_store)]) -> Response:
        try:
            found = is_valid_id(image_id) and history.delete_image(s, image_id)
        except Exception as e:
            raise unavailable("delete", e) from None  # safe to repeat: it resumes
        if not found:
            raise HTTPException(status_code=404, detail="not found")
        return Response(status_code=204)

    index = settings.static_dir / "index.html" if settings.static_dir else None
    if index is not None and index.is_file():
        # Read once: the built UI never changes while the process runs.
        page = index.read_bytes()
        # The link is a capability (D-040): keep it out of caches and search indexes.
        page_headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}

        @app.api_route("/v/{image_id}", methods=["GET", "HEAD"])
        def image_page(image_id: str, s: Annotated[Store, Depends(get_store)]) -> HTMLResponse:
            try:
                found = find(s, image_id) is not None
            except Exception as e:
                # Type only: storage errors quote the request URL, i.e. the image ID.
                log.error("image page lookup failed: %s", type(e).__name__)
                raise HTTPException(
                    status_code=503,
                    detail="storage temporarily unavailable",
                    headers=page_headers,
                ) from None
            # Same page either way; the UI asks /api/images/<id> and shows "not found" itself.
            return HTMLResponse(page, status_code=200 if found else 404, headers=page_headers)

        @app.api_route("/history", methods=["GET", "HEAD"])
        def history_page() -> HTMLResponse:
            # The same static page for everyone; the list itself comes from /api/images.
            return HTMLResponse(page, headers=page_headers)

    if settings.static_dir and settings.static_dir.is_dir():
        # Mounted last so API routes win; html=True serves index.html at "/".
        app.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="web")

    # Added last = outermost user middleware: it times the whole stack, including
    # upload_guard's early 401/411/413 answers.
    app.add_middleware(
        MetricsMiddleware, metrics=metrics or default_metrics(), routes=app.router.routes
    )
    return app


def app_factory() -> FastAPI:
    """Entry point for uvicorn: ``uvicorn gyazo_api.main:app_factory --factory``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # The Azure SDK logs every HTTP request/response at INFO; keep only warnings.
    logging.getLogger("azure").setLevel(logging.WARNING)
    # Before anything is built: the exporter and global tracer provider must exist first.
    tracing = configure_tracing()
    settings = Settings.from_env()
    store = AzureStore(settings)
    if settings.ensure_resources:
        store.ensure_resources()
    # Here, not in create_app: tests build apps without binding a port.
    start_metrics_server(settings.metrics_port)
    app = create_app(settings, store)
    if tracing:
        instrument_app(app)
    return app
