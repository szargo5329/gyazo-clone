"""Prometheus metrics for the queue worker. See docs/metrics.md.

Labels are a fixed set of job results; no image IDs or other job data are ever labels.
Served on METRICS_PORT (9100 in the image) by prometheus_client's own HTTP server.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client import start_http_server as _start_http_server

log = logging.getLogger("gyazo_worker.metrics")

# ok        processed, job deleted
# error     transient failure, job left to reappear after the visibility timeout
# invalid   not a decodable image: marked failed, job deleted
# poison    gave up after MAX_ATTEMPTS: marked failed (or record gone), job deleted
# deleted   the owner deleted the image meanwhile: leftovers removed, job deleted
# malformed queue message that isn't a valid job: deleted unprocessed
RESULTS = ("ok", "error", "invalid", "poison", "deleted", "malformed")

# Thumbnails of images up to 10 MB: tens of ms to a few seconds, plus storage round trips.
DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
OVERVIEW_RESULTS = ("ok", "cache_hit", "failed")
# scheduled  a transient overview failure sent an overview-only retry message
# gave_up    a transient failure on the last attempt, or the retry couldn't be sent
OVERVIEW_RETRY_RESULTS = ("scheduled", "gave_up")
OVERVIEW_BUCKETS = (0.5, 1.0, 2.0, 3.0, 5.0, 8.0, 13.0, 20.0, 35.0)

QUEUE_DEPTH_INTERVAL = 15.0  # seconds; one queue-properties call per interval at most


class WorkerMetrics:
    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.jobs = Counter(
            "worker_jobs_total",
            "Queue jobs handled, by result (ok, error, invalid, poison, deleted, malformed).",
            ["result"],
            registry=registry,
        )
        self.duration = Histogram(
            "worker_job_duration_seconds",
            "Time to handle one queue job, all results.",
            buckets=DURATION_BUCKETS,
            registry=registry,
        )
        self.queue_depth = Gauge(
            "worker_queue_depth",
            "Approximate number of messages in the job queue (NaN if the last read failed).",
            registry=registry,
        )
        self.queue_depth.set(math.nan)  # unknown until the first successful read
        self.max_dequeue_count = Gauge(
            "worker_max_dequeue_count",
            "Highest dequeue count among the jobs received in the last successful poll "
            "(0 if it returned none). A job retrying toward poison shows here first.",
            registry=registry,
        )
        for result in RESULTS:  # export every series at 0 so rate() works from the start
            self.jobs.labels(result)
        # AI overview (M-AI, D-043). Cost is computed from token counts and list prices.
        self.overview_requests = Counter(
            "worker_overview_requests_total",
            "AI overview attempts, by result (ok, cache_hit, failed).",
            ["result"],
            registry=registry,
        )
        self.overview_tokens = Counter(
            "worker_overview_tokens_total",
            "Model tokens used for overviews, by kind (in, out).",
            ["kind"],
            registry=registry,
        )
        self.overview_cost = Counter(
            "worker_overview_cost_usd_total",
            "Estimated model spend for overviews in USD (tokens x list price, D-043).",
            registry=registry,
        )
        self.overview_latency = Histogram(
            "worker_overview_latency_seconds",
            "Time to generate one overview with a model call (cache hits excluded).",
            buckets=OVERVIEW_BUCKETS,
            registry=registry,
        )
        self.overview_retries = Counter(
            "worker_overview_retries_total",
            "Transient overview failures, by what happened next (scheduled, gave_up). Each "
            "retry's attempt also counts in worker_overview_requests_total.",
            ["result"],
            registry=registry,
        )
        for result in OVERVIEW_RESULTS:
            self.overview_requests.labels(result)
        for result in OVERVIEW_RETRY_RESULTS:
            self.overview_retries.labels(result)
        for kind in ("in", "out"):
            self.overview_tokens.labels(kind)


class QueueDepthPoller:
    """Refreshes worker_queue_depth from the run loop, at most once per interval.

    Runs on the worker's own thread (no extra thread, no call per scrape). A failed read
    sets NaN rather than keeping a stale number that could hide a backlog, and never raises.
    """

    def __init__(
        self,
        read_depth: Callable[[], int],
        metrics: WorkerMetrics,
        interval: float = QUEUE_DEPTH_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read_depth
        self._metrics = metrics
        self._interval = interval
        self._clock = clock
        self._next = 0.0
        self._failing = False

    def maybe_refresh(self) -> None:
        now = self._clock()
        if now < self._next:
            return
        self._next = now + self._interval
        try:
            depth = self._read()
        except Exception as e:
            self._metrics.queue_depth.set(math.nan)
            if not self._failing:  # log on the transition only, not every 15 s
                log.warning("queue depth read failed (%s); reporting NaN", type(e).__name__)
            self._failing = True
            return
        if self._failing:
            log.info("queue depth read recovered")
        self._failing = False
        self._metrics.queue_depth.set(depth)


def start_metrics_server(port: int, addr: str = "0.0.0.0") -> None:  # noqa: S104
    """Serve /metrics on its own port. 0 disables it (tests, or when not scraped)."""
    if port <= 0:
        log.info("metrics server disabled (METRICS_PORT unset or 0)")
        return
    # All interfaces so Prometheus can scrape the pod IP; the worker has no Service or
    # route, so nothing outside the cluster network can reach it.
    _start_http_server(port, addr=addr)
    log.info("metrics server listening on :%d", port)
