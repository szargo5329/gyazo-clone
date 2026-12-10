"""OpenTelemetry tracing for the worker, exported to Application Insights (D-039).

Off unless APPLICATIONINSIGHTS_CONNECTION_STRING is set, so local dev, compose and tests
run without it. Sampling comes from OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG (read by
the distro); the service name from OTEL_SERVICE_NAME (default "gyazo-worker").

What is recorded (privacy): only the worker's manual spans. "queue.process" (CONSUMER,
parented on the api's "queue.publish" via the traceparent in the message body, plus a link
to it) with messaging.system, messaging.operation.type, messaging.message.id (the queue's
own message GUID), the dequeue count and the job result; storage children ("blob.download",
"blob.upload", "table.update", "queue.delete") with no attributes. No image IDs, blob
names or URLs. All auto-instrumentation is off: azure-core would put the blob path / table
key (the image ID) into url.full. Logs and metrics are not exported (metrics are
Prometheus, D-032; log lines carry image IDs). Exception events on failed spans are
reduced to the exception type, and error status descriptions to our own short labels
(harden_span, via HardeningSpanProcessor): azure-core transport errors quote the request
URL, i.e. the image ID. Any new span must keep its attributes ID-free.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from opentelemetry.context import Context
from opentelemetry.sdk.trace import Span, SpanProcessor

log = logging.getLogger("gyazo_worker.tracing")

DEFAULT_SERVICE_NAME = "gyazo-worker"

# Only traces leave the process (D-040): logs carry image IDs, metrics are Prometheus.
EXPORTERS_FORCED_OFF = ("OTEL_LOGS_EXPORTER", "OTEL_METRICS_EXPORTER")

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


class HardeningSpanProcessor(SpanProcessor):
    """harden_span at start, for every span. Registered before the exporting processor."""

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        harden_span(span)


def _credential() -> Any:
    # Workload identity sets AZURE_CLIENT_ID (+ the federated token file) in the pod.
    client_id = os.environ.get("AZURE_CLIENT_ID")
    if client_id:
        from azure.identity import ManagedIdentityCredential

        return ManagedIdentityCredential(client_id=client_id)
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential()


def configure_tracing(default_service_name: str = DEFAULT_SERVICE_NAME) -> bool:
    """Set up export to App Insights if configured. Returns whether tracing is on."""
    connection_string = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if not connection_string:
        log.info("tracing disabled (APPLICATIONINSIGHTS_CONNECTION_STRING unset)")
        return False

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
            span_processors=[HardeningSpanProcessor()],  # runs before the exporter's processor
            instrumentation_options={lib: {"enabled": False} for lib in _DISTRO_INSTRUMENTATIONS},
            disable_logging=True,
            disable_metrics=True,
            enable_live_metrics=False,
            enable_performance_counters=False,
            disable_offline_storage=True,  # /tmp is a small emptyDir; drop spans in an outage
        )
    except Exception:
        # Tracing is not critical: a bad connection string must not crash-loop the pod.
        log.exception("tracing setup failed; continuing without tracing")
        return False
    log.info("tracing enabled (service.name=%s)", service_name)
    return True
