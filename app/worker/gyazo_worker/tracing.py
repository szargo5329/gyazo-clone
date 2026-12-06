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
Prometheus, D-032; log lines carry image IDs). Exception events on failed spans are not
redacted: our messages carry no IDs, Azure SDK errors carry an error code and request ID.
"""

from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger("gyazo_worker.tracing")

DEFAULT_SERVICE_NAME = "gyazo-worker"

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

    from azure.monitor.opentelemetry import configure_azure_monitor
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource

    service_name = os.environ.get("OTEL_SERVICE_NAME") or default_service_name
    configure_azure_monitor(
        connection_string=connection_string,  # an identifier: local auth is off (D-039)
        credential=_credential(),  # Entra auth: Monitoring Metrics Publisher on App Insights
        resource=Resource.create({SERVICE_NAME: service_name}),
        instrumentation_options={lib: {"enabled": False} for lib in _DISTRO_INSTRUMENTATIONS},
        disable_logging=True,
        disable_metrics=True,
        enable_live_metrics=False,
        enable_performance_counters=False,
        disable_offline_storage=True,  # /tmp is a small emptyDir; drop spans in an outage
    )
    log.info("tracing enabled (service.name=%s)", service_name)
    return True
