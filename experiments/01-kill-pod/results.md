# Experiment 1: kill pod — results

Status: **not run yet.** Plan: [plan.md](plan.md). Method: D-035.

Label every claim **verified** (command output, CSV, run ID), **design-verified** or
**untested**. Raw CSVs go in `data/` (no keys, no image IDs). Worker logs contain image
IDs: record counts and times only.

## 1. Run log

| Run | Date (UTC) | Owner approval (quote + time) | Commit | api / worker / smoke digests | Job name |
|---|---|---|---|---|---|
| 1a-1 | | | | | |
| 1a-2 | | | | | |
| 1a-3 | | | | | |
| 1b-1 | | | | | |

Pre-flight output (plan section 4):

```
(paste)
```

## 2. Timeline

Per run, all times UTC; source in brackets ([csv] node clock, [k8s] API server, [local]
orchestrator's `date -u`).

| Event | 1a-1 | 1a-2 | 1a-3 | 1b-1 |
|---|---|---|---|---|
| Load Job started [k8s] | | | | |
| T_kill [local] | | | | |
| `Killing` event [k8s] | | | | |
| Replacement created [k8s] | | | | |
| PodScheduled [k8s] | | | | |
| ContainersReady [k8s] | | | | |
| Ready [k8s] | | | | |
| Rollout complete [local] | | | | |
| First failed request [csv] | | | | |
| First success after [csv] | | | | |
| 1b: first / last `processed id=` on the new pod [k8s log] | | | | |

## 3. Client-side numbers (`load.py` summary lines)

```
(paste the "# " lines of each run)
```

| Run | GETs total / failed | Uploads total / failed / skipped | Failure windows (duration s, failed requests) | Error type (status or class) | GET p50 / p95 ms outside the window | Data check |
|---|---|---|---|---|---|---|
| 1a-1 | | | | | | |
| 1a-2 | | | | | | |
| 1a-3 | | | | | | |
| 1b-1 | | | | | | |

1b only: jobs handled by the old pod before `shutdown requested`: _; stranded: _;
`ready_after_s` per upload (from the `verify_status` rows): _.

## 4. Dashboard and PromQL evidence

Range: each run's Job start to Job end, step 30 s. Values or screenshot file names.

| Query (plan section 2) | 1a | 1b |
|---|---|---|
| `sum by (status_class) (rate(http_requests_total[1m]))` | | |
| 5xx error ratio | | |
| p95 latency per route | | |
| `sum by (result) (increase(worker_jobs_total[15m]))` | | |
| `max(worker_queue_depth)` | | |
| `process_start_time_seconds{namespace="gyazo"}` | | |
| `up{namespace="gyazo"}` | | |
| `kube_deployment_status_replicas_available` (if available) | | |

## 5. Recovery time

| Measure | 1a-1 | 1a-2 | 1a-3 | min / median / max | 1b-1 |
|---|---|---|---|---|---|
| Client failure window (s) | | | | | n/a |
| Delete → Ready (s) | | | | | n/a |
| Delete → last stranded image ready (s) | n/a | n/a | n/a | n/a | |

## 6. Verdict

| ID | Prediction (short) | Result | Evidence |
|---|---|---|---|
| H1a.1 | 503 from Envoy during the gap | | |
| H1a.2 | Client failure window ≤ 30 s | | |
| H1a.3 | Delete → Ready ≤ 30 s, no restart | | |
| H1a.4 | Every 201 upload verifies | | |
| H1a.5 | Worker unaffected | | |
| H1a.6 | api RED dashboard shows no 5xx | | |
| H1b.1 | All 8 ready ≤ 120 s after the delete | | |
| H1b.2 | Visibility-timeout path exercised | | |
| H1b.3 | ok = 8, no error/poison/duplicates | | |
| H1b.4 | api unaffected | | |

## 7. Lessons

-

## 8. Follow-ups

| Follow-up | Owner | Trigger |
|---|---|---|
| | | |
