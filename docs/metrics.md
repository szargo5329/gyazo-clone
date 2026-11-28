# Application metrics (Prometheus)

The API and the worker expose Prometheus metrics with `prometheus-client` (pinned in each
`pyproject.toml`). This page is the metric contract that dashboards and alerts build on.
The scrape setup (backend, ServiceMonitor or annotations, NetworkPolicy) is not here yet.

## Where they are served

| Service | Port | Path | Turned on by |
|---|---|---|---|
| api | 9100 | `/metrics` | `METRICS_PORT` (the image sets `9100`) |
| worker | 9100 | `/metrics` | `METRICS_PORT` (the image sets `9100`) |

- `METRICS_PORT` unset or `0` means no metrics server. Tests and local runs outside the image
  don't bind a port.
- The metrics server is `prometheus_client.start_http_server`, on its own port. **It is never
  on the public app port (8000).** `GET /metrics` on 8000 returns 404. Deployment rule: never add
  9100 to the Service or HTTPRoute that the gateway uses. The worker has no Service at all.
- `default-deny` NetworkPolicy blocks 9100 until a policy lets the scraper in.
- Both processes run as a single process (uvicorn without `--workers`). Running several worker
  processes would need prometheus_client multiprocess mode (`PROMETHEUS_MULTIPROC_DIR`), or
  each process would report its own counters.
- The default registry also exports `process_*` and `python_*` metrics (CPU, memory, file
  descriptors, GC).

## API: RED metrics

| Metric | Type | Labels |
|---|---|---|
| `http_requests_total` | Counter | `method`, `route`, `status_class` |
| `http_request_duration_seconds` | Histogram | `method`, `route` |

Histogram buckets (seconds): 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10.

- `route` is the matched route **template**, e.g. `/i/{image_id}`, never the real path.
  - A request that matches no route is `unmatched`.
  - Everything served by the web UI mount (`index.html`, assets, SPA 404s) is `static`.
  - `upload_guard`'s early 401/411/413 still get `route="/upload"`.
- `status_class` is `2xx`, `3xx`, `4xx` or `5xx`. An unhandled exception counts as `5xx` and is
  re-raised.
- `method` is one of the standard verbs. Anything else becomes `other`, because the client
  controls it.
- `/healthz` and `/readyz` are **not** recorded. Kubelet probe traffic would inflate the success
  rate and pull latency percentiles down, and probe failures already show in Kubernetes.
- Recorded by a pure ASGI middleware (`gyazo_api/metrics.py`), not `BaseHTTPMiddleware`, so
  request and response bodies pass through untouched.

Example queries:

```promql
# error ratio (5xx) over 5 minutes
sum(rate(http_requests_total{status_class="5xx"}[5m])) / sum(rate(http_requests_total[5m]))
# p95 latency per route
histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[5m])))
```

## Worker

| Metric | Type | Labels |
|---|---|---|
| `worker_jobs_total` | Counter | `result` |
| `worker_job_duration_seconds` | Histogram | none |
| `worker_queue_depth` | Gauge | none |

`result` values (all exported at 0 from startup):

| result | Meaning |
|---|---|
| `ok` | processed, job deleted |
| `error` | transient failure; the job reappears after the visibility timeout |
| `invalid` | not a decodable image; marked `failed`, job deleted |
| `poison` | gave up after `MAX_ATTEMPTS` (or the record is gone); job deleted |
| `malformed` | queue message that isn't a valid job; deleted unprocessed |

- Duration buckets (seconds): 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30. All handled jobs are
  observed (`malformed` messages are not, they are never handled).
- `worker_queue_depth` is the queue's `approximate_message_count` from Get Queue Metadata
  (`get_queue_properties()`). The run loop refreshes it at most every 15 s, on the worker's own
  thread: no extra thread and no storage call per scrape. When a read fails, the gauge is `NaN`,
  so it can't show a stale number that hides a backlog. The worker logs the failure once and
  keeps running. Before the first successful read it is also `NaN`.
- **Unverified:** the worker's identity has *Storage Queue Data Message Processor*. That role may
  not allow Get Queue Metadata, in which case the gauge stays `NaN` in Azure until the role
  question is settled. It works under Azurite (shared key).

## Cardinality rules

- Labels take values from a fixed set: method, route template, status class, job result.
- Never put image IDs, keys, filenames, raw paths, client IPs or other request data in a label.
  The API key is never a label.
- A new label or label value needs a reason and a fixed upper bound on series.
