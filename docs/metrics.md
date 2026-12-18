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

- `route` is the matched route **template**, e.g. `/i/{image_id}` or `/v/{image_id}`, never the real path.
  - A request that matches no route is `unmatched`.
  - Everything served by the web UI mount (`index.html`, assets, SPA 404s) is `static`.
  - `upload_guard`'s early 401/411/413 still get `route="/upload"`.
- `status_class` is `2xx`, `3xx`, `4xx` or `5xx`. An unhandled exception counts as `5xx` and is
  re-raised.
  - A client that disconnects before the response starts (the ASGI task gets
    `asyncio.CancelledError`) is recorded as status 499, nginx's "client closed request", so it
    lands in `4xx`, not `5xx`: a client going away is not a server error and must not inflate the
    error ratio. The `CancelledError` is always re-raised. If the response had already started,
    its real status is kept.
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
| `worker_max_dequeue_count` | Gauge | none |

`result` values (all exported at 0 from startup):

| result | Meaning |
|---|---|
| `ok` | processed, job deleted |
| `error` | transient failure; the job reappears after the visibility timeout |
| `invalid` | not a decodable image; marked `failed`, job deleted |
| `poison` | gave up after `MAX_ATTEMPTS`; job deleted |
| `deleted` | the owner deleted the image before or during the job (D-048); leftovers removed, job deleted |
| `malformed` | queue message that isn't a valid job; deleted unprocessed |

- `deleted` is not an error, and its span isn't marked as one. It does count in
  `sum(rate(worker_jobs_total[...]))`, the denominator of the dashboard's error ratio, so deletes
  during processing make that ratio slightly lower. Before M6b, a job whose record was gone ended
  as `poison` after five attempts.
- Duration buckets (seconds): 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30. All handled jobs are
  observed (`malformed` messages are not, they are never handled).
- `worker_queue_depth` is the queue's `approximate_message_count` from Get Queue Metadata
  (`get_queue_properties()`). The run loop refreshes it at most every 15 s, on the worker's own
  thread: no extra thread and no storage call per scrape. When a read fails, the gauge is `NaN`,
  so it can't show a stale number that hides a backlog. The worker logs the failure once and
  keeps running. Before the first successful read it is also `NaN`.
- `worker_max_dequeue_count` is the highest `dequeue_count` among the jobs returned by the last
  successful receive (0 when it returned none; malformed messages are deleted at once and don't
  count), **held for `JOB_VISIBILITY_TIMEOUT` + 30 s** (90 s by default): a lower value replaces it only after the peak is that old. A
  retried job is invisible for the visibility timeout between attempts, so without the
  hold the gauge would read 0 most of the time and a 30 s scrape would miss it. It starts at 0
  and keeps its value when a receive fails. A job that keeps failing
  climbs toward `MAX_ATTEMPTS` (5) here before it is retired as `poison`, which the M4 stuck-job
  alert (A6) uses.
- **Known gap (verified 2026-11-28 via `az role definition list`):** the worker's identity has
  *Storage Queue Data Message Processor*, and that role lacks the
  `Microsoft.Storage/storageAccounts/queueServices/queues/read` data action that Get Queue Metadata
  needs. So `worker_queue_depth` reads `NaN` on AKS until the worker also gets *Storage Queue Data
  Reader* on the `image-jobs` queue (separate infra PR, branch `infra/managed-prometheus`; an IAM
  change the owner approves). It works under Azurite (shared key).
- The read runs on the job loop, so it is bounded: 5 s server and client timeouts and no SDK
  retries (the next interval is the retry).
- `worker_overview_retries_total{result}` (Counter; `scheduled`, `gave_up`, both exported at 0):
  what happened after a *transient* AI overview failure (D-043 retry addendum). `scheduled`: an
  overview-only retry message was sent, delayed 120 s or 600 s. `gave_up`: the failure was on the
  last of 3 attempts, or the retry message couldn't be sent; the overview is then marked
  `failed`. Every retry's attempt also counts in `worker_overview_requests_total` as `ok`,
  `cache_hit` or `failed`, so `failed` still means "one attempt failed" and the
  `WorkerOverviewFailing` ratio is unchanged in meaning. Overview-only retry messages are also
  ordinary jobs in `worker_jobs_total` (`ok`, `error`, `poison`, `deleted` or `malformed`).

## Cardinality rules

- Labels take values from a fixed set: method, route template, status class, job result.
- Never put image IDs, keys, filenames, raw paths, client IPs or other request data in a label.
  The API key is never a label.
- A new label or label value needs a reason and a fixed upper bound on series.
