"""Prometheus RED metrics for the API (requests, errors, duration). See docs/metrics.md.

A pure ASGI middleware, not BaseHTTPMiddleware: it never touches the request or response
body, so uploads and streamed responses pass through unchanged.

Cardinality rules: labels are the HTTP method, the matched route *template* (never the
raw path) and the status class. Nothing user-supplied (IDs, keys, filenames) is a label.

Metrics are served on a separate port (METRICS_PORT), never on the public app port, so
the public gateway route cannot expose them. uvicorn runs one process here; with several
workers, prometheus_client's multiprocess mode would be needed instead.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from typing import Any

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, start_http_server
from starlette.routing import BaseRoute, Match, Mount

log = logging.getLogger("gyazo_api.metrics")

# Upload API: fast redirects/status reads (~10 ms) up to multi-MB uploads (seconds).
DURATION_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# Kubelet probes: high volume, not user traffic. They would inflate the success rate and
# drag latency percentiles down, and probe failures are visible in Kubernetes already.
EXCLUDED_ROUTES = frozenset({"/healthz", "/readyz"})

UNMATCHED = "unmatched"  # no route: scanners can't create new label values
STATIC = "static"  # anything served by the web UI mount (index.html, assets, SPA 404s)
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# nginx's "client closed request": the client went away before a response started.
CLIENT_CLOSED = 499


class HttpMetrics:
    """The API's metric objects, bound to one registry (tests use a fresh one each)."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.requests = Counter(
            "http_requests_total",
            "HTTP requests handled, by method, route template and status class.",
            ["method", "route", "status_class"],
            registry=registry,
        )
        self.duration = Histogram(
            "http_request_duration_seconds",
            "HTTP request duration in seconds, by method and route template.",
            ["method", "route"],
            buckets=DURATION_BUCKETS,
            registry=registry,
        )


def status_class(status: int) -> str:
    return f"{status // 100}xx" if 100 <= status <= 599 else "5xx"


def route_label(scope: dict[str, Any], routes: Iterable[BaseRoute]) -> str:
    """The matched route template, e.g. ``/i/{image_id}``, never the raw path."""
    # FastAPI sets scope["route"] once the router matched (full match or 405 method mismatch).
    route = scope.get("route")
    if isinstance(route, Mount):
        return STATIC  # a Mount("/") has path "": never emit an empty label
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    # Not routed: a middleware answered first (upload_guard's 401/411/413) or the request
    # matched no route. Match the templates ourselves; matches() is a pure check.
    for candidate in routes:
        match, _ = candidate.matches(scope)
        if match != Match.NONE:
            return STATIC if isinstance(candidate, Mount) else getattr(candidate, "path", UNMATCHED)
    return UNMATCHED


class MetricsMiddleware:
    def __init__(self, app: Any, metrics: HttpMetrics, routes: Iterable[BaseRoute]) -> None:
        self.app = app
        self.metrics = metrics
        self.routes = routes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = 500  # if the app raises before sending a response, that's a 5xx
        response_started = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                status = message["status"]
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            # Client disconnected before the response started: not a server error, so
            # record 499 (status_class 4xx) instead of the 500 default. Always re-raised.
            if not response_started:
                status = CLIENT_CLOSED
            raise
        except Exception:
            if not response_started:
                status = 500  # re-raised below: ServerErrorMiddleware still sends the 500
            raise
        finally:
            self._record(scope, status, time.perf_counter() - start)

    def _record(self, scope: dict[str, Any], status: int, seconds: float) -> None:
        route = route_label(scope, self.routes)
        if route in EXCLUDED_ROUTES:
            return
        method = scope.get("method", "")
        method = method if method in METHODS else "other"  # method is client-controlled
        self.metrics.requests.labels(method, route, status_class(status)).inc()
        self.metrics.duration.labels(method, route).observe(seconds)


def start_metrics_server(port: int, addr: str = "0.0.0.0") -> None:  # noqa: S104
    """Serve /metrics on its own port. 0 disables it (tests, or when not scraped)."""
    if port <= 0:
        log.info("metrics server disabled (METRICS_PORT unset or 0)")
        return
    # Binds all interfaces so Prometheus can scrape the pod IP. Deployment rule: never add
    # this port to the Service/HTTPRoute the gateway uses, so it stays off the internet.
    start_http_server(port, addr=addr)
    log.info("metrics server listening on :%d", port)
