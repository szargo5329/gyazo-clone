"""OpenTelemetry tracing for the API, exported to Application Insights (D-039).

Off unless APPLICATIONINSIGHTS_CONNECTION_STRING is set, so local dev, compose and tests
run without it. Sampling comes from OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG (read by
the distro); the service name from OTEL_SERVICE_NAME (default "gyazo-api").

What is recorded (privacy; checked by the security review):
- Server spans (FastAPI): name "<METHOD> <route template>", e.g. "GET /i/{image_id}".
  Attributes: method, route template, status code, scheme, host/port, protocol version,
  user agent. URL attributes (http.url, url.full, http.target, url.path) are rewritten by
  redact_span: the query string is cut and the image-ID path segment becomes "{id}".
  url.query, the client address/port and any header attribute become "REDACTED".
  redact_span runs as the instrumentation's server_request_hook, i.e. after the ASGI
  middleware has (re)set the request attributes, and again from RedactingSpanProcessor
  at span start for any other span. /healthz and /readyz produce no spans. No headers are
  captured (the capture env vars are removed before instrumenting), so X-API-Key never
  reaches a span; bodies never do.
- Manual spans: "queue.publish" (PRODUCER) and the storage writes ("blob.upload",
  "table.insert", "table.delete", ...), with fixed attributes only: no image IDs, blob names
  or SAS URLs.
- Azure SDK and HTTP-client auto-instrumentation is OFF: azure-core puts the request URL
  (blob path / table key, i.e. the image ID) into url.full after the span has started,
  where a processor can no longer rewrite it. The manual spans above replace it.
- Logs and metrics are not exported by the distro: metrics are Prometheus (D-032), and
  log lines carry image IDs.
- Exception events keep only the exception type, and error status descriptions keep
  only our own short labels (harden_span): azure-core transport errors quote the request
  URL, i.e. the image ID, in their message.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from opentelemetry.context import Context
from opentelemetry.sdk.trace import Span, SpanProcessor

log = logging.getLogger("gyazo_api.tracing")

DEFAULT_SERVICE_NAME = "gyazo-api"

# Only traces leave the process (D-040): logs carry image IDs, metrics are Prometheus.
EXPORTERS_FORCED_OFF = ("OTEL_LOGS_EXPORTER", "OTEL_METRICS_EXPORTER")
REDACTED = "REDACTED"

# Every library the distro can auto-instrument, all switched off. FastAPI is instrumented
# explicitly (instrument_app) so probes and per-ASGI-message spans can be excluded.
_DISTRO_INSTRUMENTATIONS = (
    "azure_sdk",
    "django",
    "fastapi",
    "flask",
    "httpx",
    "httpx2",
    "psycopg2",
    "requests",
    "urllib",
    "urllib3",
)

# Header capture is opt-in via these env vars; removing them keeps it off whatever the
# deployment sets (the API key arrives as X-API-Key).
HEADER_CAPTURE_ENV = (
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE",
)

EXCLUDED_URLS = "/healthz,/readyz"  # kubelet probes: high volume, no value as traces

_URL_KEYS = frozenset({"http.url", "url.full", "http.target", "url.path"})
_DROP_KEYS = frozenset(
    {
        "url.query",
        "client.address",
        "client.port",
        "net.peer.ip",
        "net.peer.port",
        "network.peer.address",
        "network.peer.port",
        "http.client_ip",
    }
)
_HEADER_PREFIXES = ("http.request.header.", "http.response.header.")
# The ID segment of the short-link, image-page and status routes, whatever its shape (a mistyped ID
# is still close to a real one), plus any bare 22-char base62 segment (the ID format).
_ID_ROUTE = re.compile(r"/(i|v|api/images)/(?!{)[^/?#]+")  # not a {template}
_ID_SEGMENT = re.compile(r"(?<=/)[0-9A-Za-z]{22}(?=/|$)")


def scrub_url(value: str) -> str:
    """Drop query/fragment and replace image-ID path segments with ``{id}``."""
    value = value.split("#", 1)[0].split("?", 1)[0]
    value = _ID_ROUTE.sub(lambda m: f"/{m.group(1)}/{{id}}", value)
    return _ID_SEGMENT.sub("{id}", value)


def redact_span(span: Any) -> None:
    """Rewrite URL, query, client-address and header attributes of a live span.

    Only works while the span is writable (before end): a processor's on_end gets a
    read-only copy. Never raises, so it can't break a request.
    """
    try:
        if not span.is_recording():
            return  # not sampled: nothing is exported
        name = getattr(span, "name", None)
        if isinstance(name, str) and scrub_url(name) != name:
            span.update_name(scrub_url(name))
        for key, value in dict(getattr(span, "attributes", None) or {}).items():
            if key in _URL_KEYS and isinstance(value, str):
                scrubbed = scrub_url(value)
                if scrubbed != value:
                    span.set_attribute(key, scrubbed)
            elif key in _DROP_KEYS or key.startswith(_HEADER_PREFIXES):
                span.set_attribute(key, REDACTED)
    except Exception:
        log.exception("span redaction failed")


# Exception text can carry an image ID: an azure-core transport error quotes the request
# URL ("... url: /<container>/img/<id>"). So every span gets a record_exception that keeps
# only the exception type, and a set_status that drops any description that isn't one of
# our own short labels (use_span would otherwise set "<Type>: <message>"). Patched per
# span instance at start, so it covers every caller: the ASGI middleware, use_span,
# Span.__exit__ and our own code.
_SAFE_DESCRIPTION = re.compile(r"^[a-z_]{1,32}$")


def harden_span(span: Any) -> None:
    """Make exception events and status descriptions of a live span ID-free. Never raises."""
    try:
        from opentelemetry.trace import Status, StatusCode

        add_event = span.add_event
        set_status = span.set_status

        def record_exception(exception, attributes=None, timestamp=None, escaped=False):  # noqa: ANN001, ANN202
            attrs = {
                "exception.type": type(exception).__qualname__,
                "exception.escaped": str(escaped),
            }
            add_event("exception", attributes=attrs, timestamp=timestamp)

        def safe_set_status(status, description=None):  # noqa: ANN001, ANN202
            if isinstance(status, Status):
                code, description = status.status_code, status.description
            else:
                code = status
            if code is not StatusCode.ERROR or not (
                description and _SAFE_DESCRIPTION.match(description)
            ):
                description = None
            set_status(Status(code, description))

        span.record_exception = record_exception
        span.set_status = safe_set_status
    except Exception:
        log.exception("span hardening failed")


def _server_request_hook(span: Any, scope: dict[str, Any]) -> None:
    redact_span(span)


class RedactingSpanProcessor(SpanProcessor):
    """harden_span + redact_span at start, for every span.

    redact_span covers attributes set at span creation.

    Not sufficient for FastAPI server spans on its own: the ASGI middleware sets the
    request attributes again right after start, so instrument_app also redacts in its
    server_request_hook. Registered before the exporting processor (configure_tracing).
    """

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        harden_span(span)
        redact_span(span)


def _credential() -> Any:
    # Workload identity sets AZURE_CLIENT_ID (+ the federated token file) in the pod.
    client_id = os.environ.get("AZURE_CLIENT_ID")
    if client_id:
        from azure.identity import ManagedIdentityCredential

        return ManagedIdentityCredential(client_id=client_id)
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential()


def configure_tracing(default_service_name: str = DEFAULT_SERVICE_NAME) -> bool:
    """Set up export to App Insights if configured. Returns whether tracing is on.

    Call before the FastAPI app is built and instrumented.
    """
    connection_string = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if not connection_string:
        log.info("tracing disabled (APPLICATIONINSIGHTS_CONNECTION_STRING unset)")
        return False
    for var in HEADER_CAPTURE_ENV:
        if os.environ.pop(var, None) is not None:
            log.warning("%s is ignored: header capture stays off", var)

    # Statsbeat (the SDK's own usage telemetry to Microsoft) is off unless set otherwise.
    os.environ.setdefault("APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL", "true")
    # azure-monitor-opentelemetry 1.8.12 ignores the disable_logging / disable_metrics
    # arguments below: _get_configurations overwrites them from OTEL_LOGS_EXPORTER /
    # OTEL_METRICS_EXPORTER (found live 2026-12-10: app log lines with image IDs reached
    # AppTraces). Force both pipelines off here, whatever the deployment sets.
    for var in EXPORTERS_FORCED_OFF:
        if os.environ.get(var, "none").strip().lower() != "none":
            log.warning("%s is ignored: only traces are exported", var)
        os.environ[var] = "none"
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource

        service_name = os.environ.get("OTEL_SERVICE_NAME") or default_service_name
        configure_azure_monitor(
            connection_string=connection_string,  # an identifier: local auth is off (D-039)
            credential=_credential(),  # Entra auth: Monitoring Metrics Publisher on App Insights
            resource=Resource.create({SERVICE_NAME: service_name}),
            span_processors=[RedactingSpanProcessor()],  # runs before the exporter's processor
            instrumentation_options={lib: {"enabled": False} for lib in _DISTRO_INSTRUMENTATIONS},
            disable_logging=True,
            disable_metrics=True,
            enable_live_metrics=False,
            enable_performance_counters=False,
            # The retry cache lives under /tmp, which is the pod's 64 Mi upload spool
            # (deploy/manifests/api.yaml); losing spans in an outage beats failing uploads.
            disable_offline_storage=True,
            browser_sdk_loader_config={"enabled": False},  # never inject JS (strict CSP)
        )
    except Exception:
        # Tracing is not critical: a bad connection string must not crash-loop the pod.
        log.exception("tracing setup failed; continuing without tracing")
        return False
    log.info("tracing enabled (service.name=%s)", service_name)
    return True


def instrument_app(app: Any, tracer_provider: Any = None) -> None:
    """Server spans for the FastAPI app. tracer_provider is for tests (default: global)."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        server_request_hook=_server_request_hook,  # after the middleware sets attributes
        excluded_urls=EXCLUDED_URLS,
        exclude_spans=["receive", "send"],  # one span per request, not per ASGI message
    )
