# Experiment 1: kill pod — results

Status: **run 2026-11-29 (UTC), written up; one 1a re-run after D-049 on 2026-12-18, written up in
[Re-run after D-049](#re-run-after-d-049-2026-12-18) at the end.** Plan: [plan.md](plan.md). Method: D-035.

Label every claim **verified** (command output, CSV, run ID), **design-verified** or
**untested**. Raw CSVs go in `data/` (no keys, no image IDs). Worker logs contain image
IDs: record counts and times only.

**Summary.** Deleting the only api pod under load caused a **2.5 s** client-visible outage
in each of three runs (5–6 failed requests out of about 1,008; HTTP 503 plus one client
timeout), with no data loss. The replacement pod was Ready about **13 s** after the
delete. The outage was much shorter than modelled (12–20 s) because clients recovered
about 8–9 s **before** the new pod was Ready: Envoy Gateway kept routing to the not-Ready
pod. The api's own metrics showed no errors at all (run 1a-1 queried), so an availability SLO has to be
measured at the edge. Deleting the worker mid-batch lost nothing: a stranded message (attribution inferred) came
back after the 60 s visibility timeout and was processed once (8/8 images, 0 duplicates).

## 1. Run log

All runs by the orchestrator against the dev cluster, commit **main `f319f89`**. Images
(digest-pinned in `deploy/manifests`): api `gyazo-api@sha256:aa70ad14…` (build of
`e88945a`), worker `gyazo-worker@sha256:e893fe90…`, smoke/load `gyazo-smoke@sha256:7612eb03…`
(build of `b5698f3`, contains `load.py`). (Verified: orchestrator's run record.)

Owner approvals are quoted from the chat on 2026-11-29 (UTC); each was given before the
step it covers. The exact chat time of each message was not recorded, so the date column
gives the run's start instead.

| Run | Date (UTC) | Owner approval (quote) | Commit | api / worker / smoke digests | Job name | CSV |
|---|---|---|---|---|---|---|
| pre-flight smoke | 2026-11-29 ~02:05 | "Yes, run smoke" | f319f89 | aa70ad14… / e893fe90… / 7612eb03… | `smoke-20261128210511` (name in EST, UTC−5) | — |
| templates (5.0) | 2026-11-29 ~02:06 | "Yes, install" | f319f89 | — / — / 7612eb03… | CronJobs `load-steady`, `load-burst` (suspended) | — |
| 1a-1 | 2026-11-29 02:07:35 | "Yes, run 1a" | f319f89 | aa70ad14… / e893fe90… / 7612eb03… | `load-steady-1795918053` | [1a-20261129T020732Z.csv](data/1a-20261129T020732Z.csv) |
| 1a-2 | 2026-11-29 02:26 | "Yes, two more" | f319f89 | same | `load-steady-1795919172` | [1a-20261129T022612Z.csv](data/1a-20261129T022612Z.csv) |
| 1a-3 | 2026-11-29 02:39 | "Yes, two more" (same approval) | f319f89 | same | `load-steady-1795919967` | [1a-20261129T023927Z.csv](data/1a-20261129T023927Z.csv) |
| 1b-a | 2026-11-29 02:54 | "Yes, run 1b" | f319f89 | same | `load-burst-1795920868` | [1b-20261129T025428Z.csv](data/1b-20261129T025428Z.csv) |
| 1b-b (repeat) | 2026-11-29 03:05 | "Yes, repeat 1b" | f319f89 | same | `load-burst-1795921523` | [1b-20261129T030523Z.csv](data/1b-20261129T030523Z.csv) |
| 1b-hard | 2026-11-29 03:11 | "Run hard-kill" | f319f89 | same | `load-burst-1795921908` | [1b-20261129T031148Z.csv](data/1b-20261129T031148Z.csv) |
| clean-up (5.3) | 2026-11-29 ~03:22 | "Yes, clean up" | f319f89 | — | `kubectl delete -k deploy/manifests/experiments` | — |

Deviation from the plan (verified from the run output): the hard-kill variant used
`kubectl delete pod --grace-period=0 --force`, not the plan's `--grace-period=1`. The owner
chose a hard kill after two inconclusive 1b runs, as plan section 1b allows. The 1a runs
started 19 and 13 min apart, more than the 5 min minimum.

Pre-flight output (plan section 4; verified, orchestrator-run):

```
# before 1a-1, 02:06Z
api 1/1, worker 1/1 (0 restarts), no Pending pods
kubectl describe node: cpu requests 1792m (94%) of 1900m allocatable -> 108m free (>= 75m: OK)
gyazo-tls READY=True (production issuer)
cronjobs smoke / load-steady / load-burst: SUSPEND=True, image gyazo-smoke@7612eb03
kube_deployment_status_replicas_available{namespace="gyazo"}: api=1 worker=1  (pre-flight 7 OK)
smoke-20261128210511: 15/15 PASS on the new smoke image

# before 1a-2 and 1a-3 (each)
preflight: cpu requests=1792m alloc=1900m free=108m
preflight: api 1/1
preflight: worker 1/1

# before 1b-a, 1b-b, 1b-hard (each)
preflight: free=108m

# baseline check at t >= 180 s, before each 1a delete
1a-1: rows=393 failed=0 429s=0
1a-2: rows=385 failed=0 429s=0
1a-3: rows=386 failed=0 429s=0
```

Clean-up (plan section 5.3; verified, orchestrator-run after the owner's "Yes, clean up",
2026-11-29 ~03:22 UTC):

```
kubectl -n gyazo get deploy api worker            -> api 1/1, worker 1/1
kubectl diff -k deploy/manifests                  -> empty, exit 0 (no drift from the experiment)
kubectl delete -k deploy/manifests/experiments    -> cronjob load-burst, cronjob load-steady,
                                                     networkpolicy load deleted
remaining in gyazo: cronjob smoke + the app's NetworkPolicies; no Pending pods;
public https /healthz 200; no data deleted (test uploads stay in storage, plan 5.3)
```

The nightly `aks-power` stop (06:17 UTC) was never within 60 minutes of a run start (the
last run ended 03:17 UTC). No abort criterion was hit in any run: no Pending pod, no 429,
no window over 2 min (verified: run output and CSVs).

## 2. Timeline

All times UTC; source in brackets ([csv] node clock, [k8s] API server, 1 s resolution,
[local] orchestrator's `date -u`, [log] kubelet timestamps on the container log). Clocks
are compared at about 1 s accuracy (plan section 3). n/r = not recorded.

### 1a: api pod

| Event | 1a-1 | 1a-2 | 1a-3 |
|---|---|---|---|
| First request (seed) [k8s Job start / csv seed row] | 02:07:35 [k8s] | 02:26:15.5 [csv] | 02:39:30.3 [csv] |
| T_kill [local] | 02:10:53.300 | 02:29:19.302 | 02:42:34.849 |
| `Killing` event [k8s] | n/r | n/r | n/r |
| Replacement created [k8s] | 02:10:54 | 02:29:20 | 02:42:36 |
| PodScheduled [k8s] | 02:10:54 | 02:29:20 | 02:42:36 |
| PodReadyToStartContainers [k8s] | 02:10:55 | 02:29:21 | 02:42:37 |
| ContainersReady [k8s] | n/r | 02:29:32 | 02:42:47 |
| Ready [k8s] | 02:11:06 | 02:29:32 | 02:42:47 |
| Rollout complete [local] | 02:11:06.532 | 02:29:32.604 | 02:42:47.684 |
| First failed request [csv] | 02:10:54.888 (T+1.6 s) | 02:29:21.195 (T+1.9 s) | 02:42:36.956 (T+2.1 s) |
| Last failed request sent [csv] | 02:10:56.888 (T+3.6 s) | 02:29:23.195 (T+3.9 s) | 02:42:38.956 (T+4.1 s) |
| First success after [csv] | 02:10:57.388 (T+4.1 s) | 02:29:23.695 (T+4.4 s) | 02:42:39.456 (T+4.6 s) |
| Ready − first success | ≈ 8.6 s | ≈ 8.3 s | ≈ 7.5 s |
| New pod restarts | 0 | 0 | 0 |

The Ready time has 1 s resolution and is truncated, so "Ready − first success" can be up to
1 s larger: 7.5–9.6 s over the three runs.

Extra observations (verified):
- 1a-1: the new pod's events show one `Readiness probe failed: connection refused` (the
  first probe ran before uvicorn listened). Ready came with the next probe 10 s later, as
  plan step 4 described.
- 1a-2, from the new pod's access log (read passively by the orchestrator): uvicorn logged
  "running" at 02:29:23.50; the first client request it served (`GET /i/<id>` → 302) was
  logged at 02:29:24.16; a `POST /upload` → 201 at 02:29:25.77; then 302s every 0.5 s; its
  first `/readyz` 200 at 02:29:32.79; `Ready` at 02:29:32. So about **8.6 s of client
  traffic was served by a pod whose Ready condition was False**. Cross-check: the CSV's
  first success after the window was sent at 02:29:23.695 and took 467 ms, so it finished
  at 02:29:24.16, the access log's first client line.

GET results around each kill, one character per 0.5 s send slot from T_kill−2 s to
T_kill+13 s (`.` = 302, `X` = 503, `T` = sent then, ReadTimeout after 5 s). Computed from
the CSVs (verified):

```
        T-2   T_kill T+2   T+4   T+6   T+8   T+10  T+12      Ready at
1a-1    ....  ...X  TXXX  ....  ....  ....  ....  ..        T+12.7
1a-2    ....  ...X  XXXX  ....  ....  ....  ....  ..        T+12.7
1a-3    ....  ....  XXXX  X...  ....  ....  ....  ..        T+12.2
```

1a-1 also had one failed upload (503) at 02:10:56.389 (T+3.1 s). The first success after
each window was slow (196 ms, 467 ms, 209 ms against a p50 of about 12 ms): the first
request on the new pod.

### 1b: worker pod

Worker log times are relative to T_kill. The orchestrator counted them from the worker
logs, which hold image IDs and stay in its scratchpad, outside the repo (verified, counts
and times only). Upload times are from the CSV.

| Event | 1b-a | 1b-b | 1b-hard |
|---|---|---|---|
| First request (seed) [csv] | 02:54:35.1 | 03:05:30.7 | 03:11:54.9 |
| Uploads (seed + 7) answered 201 [csv] | 02:54:35.1 – 02:54:40.96 | 03:05:30.7 – 03:05:36.80 | 03:11:54.9 – 03:12:01.13 |
| T_kill [local] | 02:54:40.910 | 03:05:33.671 | 03:11:58.156 |
| Uploads already sent at T_kill [csv vs local] | 7 of 8 (8th at T+0.05 s) | 4 of 8 | 5 of 8 |
| Delete command | `delete pod` (30 s grace) | `delete pod` (30 s grace) | `delete pod --grace-period=0 --force` |
| `shutdown requested` on the old pod [log] | T+1.4 s (02:54:42.29) | T+1.4 s | T+1.25 s |
| Old pod `processed id=` [log] | 8, at T−2.5 … T+0.9 s | 3, at T+0.2 … T+1.5 s | 3, at T+0.2 … T+1.3 s |
| New pod | `worker-f6d8f64fd-frw2h` | `worker-f6d8f64fd-4m4vk` | `worker-f6d8f64fd-cgxzv` |
| New pod first / last `processed id=` [log] | none | T+3.8 s / T+5.3 s (5 jobs) | T+3.6 s / **T+61.4 s** (5 jobs: 4 at T+3.6…4.8 s, 1 at T+61.4 s) |
| Worker after the run | 1/1 | 1/1 | 1/1 |

Kubernetes condition times for the 1b replacement pods were not recorded (n/r). The worker
has no probes, so its log is the better clock anyway.

## 3. Client-side numbers (`load.py` summary lines)

```
== 1a-1 (1a-20261129T020732Z.csv)
# load.py target=view duration=480.0 get_rps=2.0 upload_interval=10.0 burst=0 image_px=64
# seed: total=1 ok=1 [201=1] p50_ms=128.5 p95_ms=128.5 max_ms=128.5
# view: total=960 ok=955 [302=955 503=4 ReadTimeout=1] p50_ms=12.3 p95_ms=29.0 max_ms=213.7
# upload: total=47 ok=46 [201=46 503=1] p50_ms=37.4 p95_ms=98.1 max_ms=124.5
# verify_status: total=47 ok=47 [200=47] p50_ms=11.4 p95_ms=22.3 max_ms=45.5
# verify_view: total=47 ok=47 [302=47] p50_ms=11.1 p95_ms=13.9 max_ms=17.8
# failure window: t=198.656..201.156 duration_s=2.500 failed_requests=6
# data check: PASS (failed verify rows=0)

== 1a-2 (1a-20261129T022612Z.csv)
# load.py target=view duration=480.0 get_rps=2.0 upload_interval=10.0 burst=0 image_px=64
# seed: total=1 ok=1 [201=1] p50_ms=179.7 p95_ms=179.7 max_ms=179.7
# view: total=960 ok=955 [302=955 503=5] p50_ms=12.6 p95_ms=26.5 max_ms=467.3
# upload: total=47 ok=47 [201=47] p50_ms=38.8 p95_ms=58.4 max_ms=82.0
# verify_status: total=48 ok=48 [200=48] p50_ms=10.8 p95_ms=14.7 max_ms=16.0
# verify_view: total=48 ok=48 [302=48] p50_ms=10.6 p95_ms=23.1 max_ms=44.0
# failure window: t=185.701..188.201 duration_s=2.500 failed_requests=5
# data check: PASS (failed verify rows=0)

== 1a-3 (1a-20261129T023927Z.csv)
# load.py target=view duration=480.0 get_rps=2.0 upload_interval=10.0 burst=0 image_px=64
# seed: total=1 ok=1 [201=1] p50_ms=190.2 p95_ms=190.2 max_ms=190.2
# view: total=960 ok=955 [302=955 503=5] p50_ms=12.6 p95_ms=26.6 max_ms=209.3
# upload: total=47 ok=47 [201=47] p50_ms=39.1 p95_ms=64.3 max_ms=89.9
# verify_status: total=48 ok=48 [200=48] p50_ms=11.2 p95_ms=33.7 max_ms=48.6
# verify_view: total=48 ok=48 [302=48] p50_ms=11.2 p95_ms=15.5 max_ms=17.4
# failure window: t=186.749..189.249 duration_s=2.500 failed_requests=5
# data check: PASS (failed verify rows=0)

== 1b-a (1b-20261129T025428Z.csv)
# load.py target=view duration=300.0 get_rps=2.0 upload_interval=0.0 burst=7 image_px=6000
# seed: total=1 ok=1 [201=1] p50_ms=155.2 p95_ms=155.2 max_ms=155.2
# view: total=600 ok=600 [302=600] p50_ms=12.3 p95_ms=21.6 max_ms=114.8
# upload: total=7 ok=7 [201=7] p50_ms=46.0 p95_ms=97.1 max_ms=97.1
# verify_status: total=8 ok=8 [200=8] p50_ms=10.4 p95_ms=21.2 max_ms=21.2
# verify_view: total=8 ok=8 [302=8] p50_ms=10.6 p95_ms=11.3 max_ms=11.3
# data check: PASS (failed verify rows=0)

== 1b-b (1b-20261129T030523Z.csv)
# load.py target=view duration=300.0 get_rps=2.0 upload_interval=0.0 burst=7 image_px=6000
# seed: total=1 ok=1 [201=1] p50_ms=154.7 p95_ms=154.7 max_ms=154.7
# view: total=600 ok=600 [302=600] p50_ms=12.6 p95_ms=23.2 max_ms=145.4
# upload: total=7 ok=7 [201=7] p50_ms=40.7 p95_ms=152.4 max_ms=152.4
# verify_status: total=8 ok=8 [200=8] p50_ms=11.4 p95_ms=13.5 max_ms=13.5
# verify_view: total=8 ok=8 [302=8] p50_ms=11.4 p95_ms=21.3 max_ms=21.3
# data check: PASS (failed verify rows=0)

== 1b-hard (1b-20261129T031148Z.csv)
# load.py target=view duration=300.0 get_rps=2.0 upload_interval=0.0 burst=7 image_px=6000
# seed: total=1 ok=1 [201=1] p50_ms=139.8 p95_ms=139.8 max_ms=139.8
# view: total=600 ok=600 [302=600] p50_ms=12.4 p95_ms=24.2 max_ms=43.5
# upload: total=7 ok=7 [201=7] p50_ms=51.2 p95_ms=88.7 max_ms=88.7
# verify_status: total=8 ok=8 [200=8] p50_ms=11.5 p95_ms=26.2 max_ms=26.2
# verify_view: total=8 ok=8 [302=8] p50_ms=10.9 p95_ms=14.8 max_ms=14.8
# data check: PASS (failed verify rows=0)
```

GET p50/p95 "outside the window" are recomputed from the CSV rows (successful views, with
the failure window ±1 s left out); 1b has no window, so all views count.

| Run | GETs total / failed | Uploads total / failed / skipped | Failure windows (duration s, failed requests) | Error type (status or class) | GET p50 / p95 ms outside the window | Data check |
|---|---|---|---|---|---|---|
| 1a-1 | 960 / 5 | 47 (+ seed) / 1 / 0 | 1 window: 2.5 s, 6 | 4× view 503, 1× upload 503, 1× view `ReadTimeout` (sent at T+2.1 s, 5.0 s client timeout) | 12.3 / 28.9 | PASS (47/47) |
| 1a-2 | 960 / 5 | 47 (+ seed) / 0 / 0 | 1 window: 2.5 s, 5 | 5× view 503 | 12.6 / 24.9 | PASS (48/48) |
| 1a-3 | 960 / 5 | 47 (+ seed) / 0 / 0 | 1 window: 2.5 s, 5 | 5× view 503 | 12.6 / 26.3 | PASS (48/48) |
| 1b-a | 600 / 0 | 7 (+ seed) / 0 / 0 | none | — | 12.4 / 21.6 | PASS (8/8) |
| 1b-b | 600 / 0 | 7 (+ seed) / 0 / 0 | none | — | 12.6 / 23.2 | PASS (8/8) |
| 1b-hard | 600 / 0 | 7 (+ seed) / 0 / 0 | none | — | 12.4 / 24.2 | PASS (8/8) |

All verified from the CSVs. The 1a-1 upload that got 503 was never accepted, so there was
nothing to lose; a real client would have to retry it.

1b only (worker logs, orchestrator-counted; verified):
- jobs handled by the old pod: 8 (1b-a), 3 (1b-b), 3 (1b-hard; in 1b-b and 1b-hard the
  last of them was the job in progress at `shutdown requested`);
- stranded (received by the old pod, never started, processed after the visibility
  timeout): 0, 0, **1** (processed by the new pod at T+61.4 s; count and time verified,
  the received-by-the-old-pod / never-started attribution design-verified);
- every run: 8 `processed id=` lines in total, 8 unique IDs, **0 duplicates**;
- `ready_after_s` per upload (from the `verify_status` rows): 300.6–306.4 s in all three
  runs. This is **not a recovery measure**: `load.py` checks status only in the verify
  phase after the 300 s of GETs, so the value means "time from upload to the end-of-run
  check". Processing times come from the worker logs above (follow-up 7).

## 4. Dashboard and PromQL evidence

Only queries over run 1a-1 were captured (orchestrator, against `amw-gyazo-dev`, a 12 min
window after that run). No PromQL was captured for 1a-2, 1a-3 or the 1b runs, and **no
dashboard screenshots were taken**, so the panel-level view of the experiment is
**untested**. The client CSV is the primary evidence by design (D-035); the verdicts that
lean on Prometheus say so below.

| Query (plan section 2) | 1a (run 1a-1 only) | 1b |
|---|---|---|
| `sum by (status_class) (rate(http_requests_total[1m]))` (captured as `increase(...)` over 12 min) | 2xx 46.2, 3xx 957, 4xx 0, **no 5xx series** (verified) | not captured |
| 5xx error ratio | 0: there is no 5xx series (verified, from the row above) | not captured |
| p95 latency per route | not captured | not captured |
| `sum by (result) (increase(worker_jobs_total[15m]))` (12 min window) | ok 49.3; error, poison, invalid, malformed 0 (verified) | not captured; the worker logs are the primary evidence (H1b.3) |
| `max(worker_queue_depth)` | not captured | not captured |
| `process_start_time_seconds{namespace="gyazo"}` | not captured | not captured |
| `up{namespace="gyazo"}` | `up{job="gyazo/api"}` only for the new pod after the run (verified) | not captured |
| `kube_deployment_status_replicas_available` | exists: api=1, worker=1 at pre-flight (verified); not captured over the run | not captured |

The 2xx/3xx/ok magnitudes fit the run's load phase (46 accepted uploads, 955 views, about
48 jobs); the exact window edges were not recorded, so the verify phase may lie partly
outside it, and `increase()` extrapolates (hence the fractions).

## 5. Recovery time

| Measure | 1a-1 | 1a-2 | 1a-3 | min / median / max | 1b-a | 1b-b | 1b-hard |
|---|---|---|---|---|---|---|---|
| Client failure window (s) [csv] | 2.5 | 2.5 | 2.5 | 2.5 / 2.5 / 2.5 | n/a | n/a | n/a |
| Delete → first failure (s) [local→csv] | 1.6 | 1.9 | 2.1 | 1.6 / 1.9 / 2.1 | n/a | n/a | n/a |
| Delete → Ready (s) [local→k8s, 1 s resolution] | 12.7 | 12.7 | 12.2 | 12.2 / 12.7 / 12.7 (≈ 13 s) | n/a | n/a | n/a |
| Delete → rollout complete (s) [local] | 13.2 | 13.3 | 12.8 | 12.8 / 13.2 / 13.3 | n/a | n/a | n/a |
| Delete → last image processed (s) [local→log] | n/a | n/a | n/a | n/a | 0.9 (nothing stranded) | 5.3 (nothing stranded) | **61.4** (1 stranded) |

All verified (sources in brackets; cross-clock values at about 1 s accuracy).

## 6. Verdict

| ID | Prediction (short) | Result | Evidence |
|---|---|---|---|
| H1a.1 | 503 from Envoy during the gap, from the delete until the new pod is Ready | **Refuted in part.** Error type confirmed with one exception: 15 of 16 failed requests over the three runs were HTTP 503, one was a client `ReadTimeout` (the plan lists timeouts as a refutation). Timing **refuted**: failures started 1.6–2.1 s after the delete and **ended 7.5–9.6 s before the new pod was Ready**. | CSVs (verified). The 503s did not come from the api, which counted no 5xx (H1a.6, verified), so Envoy produced them (design-verified inference: the response body and `server` header were not recorded). Pre-Ready traffic: the new pod's access log in 1a-2 (verified); explanation below (design-verified). |
| H1a.2 | Client failure window ≤ 30 s, one window | **Confirmed.** 2.5 s in each run, one window each, 5–6 failed requests. The plan expected 12–20 s and 25–40 failed GETs: the bound held, the model behind the estimate was wrong (see H1a.1). | `load.py` "failure window" lines (verified) |
| H1a.3 | Delete → Ready ≤ 30 s, no restart | **Confirmed.** 12.2–12.7 s (≈ 13 s), `restartCount` 0 in all three runs; inside the expected 12–20 s. | k8s condition times, rollout status (verified) |
| H1a.4 | Every 201 upload verifies | **Confirmed.** Data check PASS in all three runs: 140 uploads + 3 seeds, all `ready` and 302. | `load.py` data check, exit code 0 (verified) |
| H1a.5 | Worker unaffected | **Confirmed.** Worker restarts 0 after each run (verified); `worker_jobs_total` non-ok results 0 over run 1a-1 (verified). Not queried for 1a-2 and 1a-3, where the passing data check shows every upload was processed. | run output, PromQL (section 4) |
| H1a.6 | api RED dashboard shows no 5xx | **Confirmed** (run 1a-1 queried). No 5xx series at all while the client saw five 503s: the api's metrics cannot see this outage. Only `up` showed the change (a new pod series). The dashboard panels themselves were not looked at (untested). | PromQL over 1a-1 (verified) |
| H1b.1 | All 8 ready ≤ 120 s after the delete | **Confirmed** in all three runs: last image processed at T+0.9 s, T+5.3 s and T+61.4 s; data check PASS 8/8 each. | worker logs (verified, counts and times only), CSV data check (verified) |
| H1b.2 | Visibility-timeout path exercised | **1b-a inconclusive**: the old pod processed all 8 between T−2.5 s and T+0.9 s. **1b-b inconclusive** for the retry path: the old pod got SIGTERM at T+1.4 s, finished its current job and stopped; the new pod processed the other 5 at T+3.8–5.3 s, so nothing waited for the timeout (graceful shutdown **verified**). **1b-hard confirmed**: one message abandoned by the old pod reappeared and was processed by the new pod at **T+61.4 s**, matching the 60 s visibility timeout. | worker logs: count and T+61.4 s time verified; abandonment by the old pod design-verified (no receive line logged) |
| H1b.3 | ok = 8, no error/poison/duplicates | **Confirmed** in all three runs from the primary evidence: 8 `processed id=` lines, 8 unique, 0 duplicates, no error or poison lines. The Prometheus cross-check was not captured (untested). | worker logs (verified) |
| H1b.4 | api unaffected | **Confirmed.** 600/600 views and 7/7 uploads in each run, no failure window. | CSVs (verified) |

### Why the outage was 2.5 s and not 12–20 s

What the plan assumed (1a steps 1 and 5): no traffic reaches the replacement until it is
Ready, so the outage lasts from the delete until Ready.

What happened instead:
- **Observed (verified):** in 1a-2 the new pod served client requests from 02:29:24.16,
  8.6 s before its Ready condition (02:29:32), and the CSV failure window ended at that
  moment.
- **Explanation (design-verified from Envoy Gateway source and Envoy docs, by the
  researcher; not tested in isolation):** Envoy Gateway v1.10.0 does not drop not-ready
  endpoints. When it builds the Envoy cluster from the EndpointSlice
  (`getIREndpointsFromEndpointSlice`), it keeps not-ready and terminating endpoints and
  marks them `DRAINING` (`cluster.go` → `HealthStatus_DRAINING`). Envoy's **panic
  threshold** (default 50 %) then applies: when fewer than half the hosts are healthy
  (here 0 of 1), Envoy ignores health and balances across all hosts, draining ones
  included. With a single replica that means traffic goes to whichever pod exists, Ready
  or not. (AWS comparison: an ALB with every target unhealthy "fails open" and sends to
  all targets; same idea.)
- **So the 2.5 s is the "nobody listens" gap (design-verified):** the old uvicorn exits
  about 1 s after SIGTERM (there is no `preStop`), the new container needs about 3 s from
  creation to listen (1a-2: created 02:29:20, uvicorn "running" 02:29:23.50), and Envoy's
  attempts in between fail with 503. Envoy kept sending to the old pod for about
  1.6–2.1 s after the delete (the first failure), which answers the plan's "terminating
  endpoint" blind spot.
- The `ReadTimeout` in 1a-1 (sent at T+2.1 s, inside the window) is probably a request
  that reached the old pod's socket as it shut down and never got an answer (untested).

Consequence: the readiness probe does not protect clients from a cold pod here. In these
runs that was harmless (the app answers as soon as uvicorn listens; the first request was
only slower, 196–467 ms), but a pod that listens before it can serve would return errors
instead of Envoy's 503s.

## 7. Lessons

- **The bound held, the model didn't** (verified). Every 1a number was inside its bound,
  but the predicted 12–20 s outage was really 2.5 s, because Envoy Gateway routes to
  not-Ready endpoints when none is Ready (design-verified mechanism, verified effect).
  Writing the step-by-step model down first is what made the surprise visible.
- **With one replica, readiness doesn't gate traffic** (verified effect). The probe
  decides when Kubernetes calls the pod Ready, not when it gets traffic. The remaining
  2.5 s is the gap between the old process exiting and the new one listening, so the fix
  is a `preStop` delay on the old pod (keep it serving a few seconds) and, for zero
  downtime, a second replica; a faster probe alone would change nothing (design-verified).
- **The api's RED metrics are blind to edge failures** (verified, H1a.6). The client saw
  503s; the api recorded 0 errors. An availability SLO (M4) must be measured at Envoy or
  by a client-side probe.
- **One kill costs a few requests, sometimes an upload** (verified): 5–6 failed requests
  per kill at 2 req/s, and once an upload (503, never accepted, so no data loss, but the
  client must retry). The worker and stored data were untouched in every run.
- **Graceful shutdown works as coded** (verified, 1b-b and 1b-hard): on SIGTERM the
  worker finishes its current job and stops; no job was processed twice in any run.
- **The visibility timeout is the safety net, and it costs a minute** (verified,
  1b-hard): the abandoned message waited 60 s (the code default; `JOB_VISIBILITY_TIMEOUT`
  is unset in the manifest) before the new pod could take it. (AWS equivalent: an SQS
  message reappearing after its visibility timeout.)
- **`--grace-period=0 --force` still delivered SIGTERM** (verified: `shutdown requested`
  at T+1.25 s). Force removed the API object at once, but the container on the node was
  still stopped with a signal it could handle (why exactly: untested, see follow-up 8).
  So the hard kill did **not** interrupt a job mid-processing: the stranded message was
  received but never started (timing verified; that attribution is design-verified, as no
  dequeue count or receive line is logged). Idempotency under a mid-job kill is still **untested**.
- **The 1b staging did not hold a full batch** (verified from the CSV against T_kill and
  the worker log times, at about 1 s accuracy). Building each 6000×6000 PNG takes about
  0.8 s, so the 8 uploads span about 6 s. In all three runs the worker was already
  processing while uploads were still arriving: in 1b-a it processed its first job at
  T−2.5 s, when the CSV shows 5 of 8 uploads; at T_kill 7, 4 and 5 of 8 had been sent.
  So the worker took messages a few at a time instead of one receive of 8, which is the
  main reason 1b-a and 1b-b stranded nothing. The run output's `queued: 8 x 201 at …`
  lines (02:54:34Z, 03:05:30Z, 03:11:54Z) carry the **first** upload's time (about 1 s apart, different clocks),
  while the CSV shows the 8th upload about 6 s later, so the "wait for seed + 7 × 201"
  step of plan 5.2 was not met as written. Next time: scale the worker up only after the
  8th upload row.
- **Evidence capture was uneven** (verified gap): PromQL only for run 1a-1, no dashboard
  screenshots, no `Killing` events, no condition times for the 1b pods, and
  `ready_after_s` measured only at the end of the run. The client CSV and the logs carried
  every verdict; experiments 2–3 should script the PromQL capture per run.

## 8. Follow-ups

| # | Follow-up | Owner | Trigger |
|---|---|---|---|
| 1 | Close the 2.5 s gap: `preStop` sleep (~5 s) on the api so the old pod keeps serving while Envoy updates, plus a `startupProbe` or readiness tuning so a cold pod isn't sent traffic before it can serve (given the H1a.1 finding, check first whether readiness changes help at all with one replica). Re-run 1a afterwards. | orchestrator proposes; owner decides | M5 (Helm chart) |
| 2 | Zero downtime for a pod delete: 2 api replicas + a PodDisruptionBudget (`minAvailable: 1`), then re-run 1a to show what they buy. Needs CPU headroom (about 110m free today, D-033), so it is a cost decision. | owner decides (cost); orchestrator proposes | M5/M6, together with the node-size gap before M-AI |
| 3 | Measure the availability SLO at the edge (Envoy metrics via a PodMonitor for the proxy, or a synthetic probe), not from the api's `http_requests_total`. | orchestrator | M4 SLO work |
| 4 | Research Envoy's panic threshold and Envoy Gateway's outlier detection / health-check settings for routing to not-Ready endpoints; decide whether to change them (with one replica, panic mode is arguably the better outcome). | researcher, then orchestrator | M4, before the SLO design |
| 5 | Make the visibility timeout explicit in the worker manifest (`JOB_VISIBILITY_TIMEOUT: "60"`) so the 60 s retry delay is visible and reviewable, and account for it in any image-processing-time SLO. | orchestrator (infra-writer) | M4 (KEDA worker) |
| 6 | Reuse `load.py` and the load Job templates for load tests and experiments 2–3; script the PromQL capture (plan section 2 queries over each run) and take dashboard screenshots per run. | orchestrator | Experiments 2–3 (M4) |
| 7 | `load.py`: poll each upload's status during the run so `ready_after_s` measures processing time, not time to the end-of-run check. | orchestrator (`app/` change, needs `/security-review`) | Before experiment 3 (saturate queue) |
| 8 | Worker-kill method: scale the worker up only after the 8th upload row; to test idempotency, interrupt a job mid-processing (an uncatchable kill, not a pod delete, since even a force delete sent SIGTERM). Ask the researcher why the force delete still sent SIGTERM. | orchestrator; owner approves the run | Next worker experiment (experiment 3, M4) |
| 9 | ~~Confirm the plan section 5.3 clean-up and record its output.~~ **Closed 2026-11-29 (verified):** after the owner's "Yes, clean up", api and worker 1/1, `kubectl diff -k deploy/manifests` empty (exit 0), load templates and NetworkPolicy `load` deleted, `/healthz` 200; output in section 1. | orchestrator; owner approves the delete | Closed |

## Re-run after D-049 (2026-12-18)

Plan: [plan.md, "Re-run after D-049"](plan.md#re-run-after-d-049-2026-12-18). One run, as the
owner approved. Run id `1a-20261218T194248Z`. CSV:
[`data/1a-20261218T194248Z.csv`](data/1a-20261218T194248Z.csv); everything else is in
[`data/1a-20261218T194248Z/`](data/1a-20261218T194248Z/).

**Summary.** With the 15 s preStop and the 1 s startup probe, deleting the only api pod
cost **4 failed requests in one 2.0 s window** (before: 5–6 failed requests in 2.5 s). The
replacement was **Ready 4 s after it was created** (before: about 12 s). The old pod's stop
cost nothing: it kept serving until the replacement was Ready, got SIGTERM 15 s after the
kill began, and exited with code 0. All four failures were Envoy `503 UF` (connection
refused) to the **new** pod's IP, sent before uvicorn listened there. That confirms the
panic-mode model: Envoy spread requests over both pods while neither was Ready, and the
not-listening one refused them. No data was lost: 47 of 47 uploads plus the seed verified,
and the worker never restarted. The remaining gap is the replacement's start-up time
(about 1.8 s), not the old pod's stop.

### How every number below was produced

All from the archived files, run from `experiments/01-kill-pod/data/` (verified):

```bash
C=1a-20261218T194248Z.csv; R=1a-20261218T194248Z
grep '^# ' $C                                              # load.py summary lines
awk -F, '!/^#/ && $1!="ts" && $8=="0"' $C                  # the failed rows
awk -F, '!/^#/ && $1!="ts" && $2>=191.5 && $2<=197' $C     # rows around the window
awk -F, '!/^#/ && $1!="ts" && $3=="view" && $8=="1" && ($2<192.258 || $2>196.259) {print $7}' $C \
  | sort -n                                                # GET p50/p95 outside the window ±1 s
jq -c 'select(.start_time >= "2026-12-18T19:46:35" and .start_time <= "2026-12-18T19:46:56")
  | [.start_time, .method, .path, .response_code, .response_flags, .upstream_host]' $R/envoy-access-window.jsonl
cat $R/envoy-access-window-counts.txt                      # Envoy codes, flags, upstream per host
jq -r --argjson t 1797623195615 '"\((.rx-$t)/1000) \(.ev) \(.name) \(.c.state) \(.cond)"' $R/pods-watch.jsonl
cat $R/api-lifecycle.txt $R/events-gyazo.tsv $R/api-pod-conditions.txt $R/run.log $R/end-state.txt
for f in $R/promql-total-*.json; do jq -c '[.data.result[] | [.metric, .value[1]]]' $f; done
```

`1797623195615` is T_kill on the orchestrator's clock in ms (`date -u -d 2026-12-18T19:46:35.615Z
+%s%3N`). Times marked [node] are converted with the skew measured in the pre-flight
(local − node = −193 ms), so **T on the node clock is 19:46:35.808**. Times relative to T
that compare two local times (watch receive times) need no conversion.

### 1. Run log

| Item | Value | Source |
|---|---|---|
| Owner approval | "Owner chose 'Yes, run it (Recommended)' for experiment 1a re-run in chat, 2026-12-18 ~18:50 UTC" (the orchestrator's record of the chat answer) | `run.log` |
| Run | `1a-20261218T194248Z`, started 19:43:18 UTC by the orchestrator (`rerun-1a.sh run`, exit 0) | `run.log` |
| Commit | `cb4d963` (branch `exp/1a-rerun`, on top of main 620e0c6) | `run.log` |
| Images | api `gyazo-api@sha256:55803342…` (#112), worker `gyazo-worker@sha256:f910cc3b…` (#112), load `gyazo-smoke@sha256:7612eb03…` | `run.log`, `events-gyazo.tsv` |
| Load Job | `load-steady-1797623001`, created 19:43:23, Complete 19:51:29, exit code 0 | `events-gyazo.tsv`, `run.log` |
| Pods | old `api-78d767d896-vkb8c` (10.244.0.87), new `api-78d767d896-ls422` (10.244.0.164) | `pods-watch.jsonl` |
| Load templates | applied by the orchestrator before the run (D-038 class 3, orchestrator-reported); still present at 20:05 UTC, all three CronJobs suspended, NetworkPolicy `load` in place (read-only `kubectl get`, verified) | — |

Pre-flight, from `run.log` (verified): api settings `15 45 1 10` (preStop, grace, startup
period, readiness period), 1388m CPU free, `load-steady` on the chart's smoke digest, Argo CD
`Synced/Healthy/Succeeded`, restarts before api 0 / worker 0, skew −193 ms (±105 ms), 633 min
to the 06:17 UTC stop, the day's `aks-power` cron already ran (12:36 UTC). Baseline gate at
19:46:33: `rows=398 views=379 failed=0 429s=0 aborted=0`. No abort criterion was hit.

### 2. Timeline

T = 19:46:35.615 local = **19:46:35.808 node**. [csv]/[envoy]/[log] use the node clock
(ms); [k8s] is the API server, 1 s resolution, truncated; [watch] is the local receive time.

| Event | Time | T+ (s) |
|---|---|---|
| T_kill, just before `kubectl delete` [local] | 19:46:35.615 | 0 |
| Old pod's `deletionTimestamp` seen [watch]; old endpoint `ready=false serving=true terminating=true` [watch] | — | 1.32; 1.3 |
| `kubectl delete` returned [local] | — | 1.336 |
| `Killing` event, old pod [k8s]; `deletionTimestamp` 19:47:22 − 45 s grace [k8s] | 19:46:37; 19:46:37 | 1.2–2.2 |
| Replacement created and scheduled [k8s]; first seen [watch] | 19:46:37 | 1.44 |
| Container started, `PodReadyToStartContainers` [k8s] | 19:46:38 | 2.2–3.2 |
| New endpoint in the slice, `ready=false serving=false` [watch] | — | 2.5 |
| First failed request sent: `503 UF` to 10.244.0.164 [csv, envoy] | 19:46:38.472 | 2.664 |
| Startup probe failed ×2, connection refused [k8s event] | 19:46:38–39 | — |
| Last failed request sent [csv] | 19:46:39.972 | 4.164 |
| uvicorn `Uvicorn running` on the new pod [log] | 19:46:40.247 | 4.439 |
| First success after the window, **served by the old pod** 10.244.0.87 [csv, envoy] | 19:46:40.473 | 4.665 |
| Startup probe `/healthz` 200, new pod [log] | 19:46:40.904 | 5.096 |
| First `/readyz` 200, new pod [log] | 19:46:41.131 | 5.323 |
| Last request to the old pod [envoy] | 19:46:40.974 | 5.166 |
| New pod `Ready` [k8s]; seen [watch]; new endpoint `ready=true` [watch] | 19:46:41 | 5.33; 5.3 |
| First request served by the new pod (66 ms) [envoy, csv] | 19:46:41.473 | 5.665 |
| Old pod `Shutting down` (SIGTERM) [log] | 19:46:52.171 | 16.363 |
| Old pod `Finished server process` [log]; container exit code 0, `Completed`, finishedAt 19:46:52 [watch] | 19:46:52.273 | 16.465 |
| Old endpoint gone from the slice [watch] | — | by 17.0 |
| Old pod `DELETED` [watch] | — | 17.42 |
| New pod restarts at the end [end-state] | 0 | — |

**The delete took effect about 1.3 s after T_kill, not 0.2–0.6 s as planned (verified,
three independent sources):** kubectl returned after 1.336 s, the watch saw the deletion at
T+1.32, and the old pod's SIGTERM came at 19:46:52.171, which is the 15 s preStop after
19:46:37.17 [node]. So kubectl.exe on Windows spent about 1.3 s before the API server
handled the delete. **Relative to the actual delete** (about T+1.3 s): failures at +1.3 to
+2.8 s, new uvicorn listening at +3.1 s, Ready at +4.0 s, SIGTERM at +15.0 s.

GET results around the kill, one character per 0.5 s send slot from T−2 s (as in section 2;
`.` = 302, `X` = 503; o/n = the pod Envoy picked, from the access log):

```
        T-2   T_kill T+2   T+4   T+6   T+8        Ready at
1a-R    ....  ....  .XXX  X...  ....  ....       T+5.3
        oooo  oooo  onnn  noon  nnnn  nnnn
```

Envoy picked the new pod for the four requests from 19:46:38.473 to 19:46:39.973 (all
refused), the old pod for the next two (19:46:40.474 and .974, both 302), and the new pod
for everything from 19:46:41.473 on. The old pod therefore kept serving through the window;
the 2.0 s window comes from four picks of the new pod in a row.

### 3. Client-side numbers

```
== 1a-R (1a-20261218T194248Z.csv)
# load.py target=view duration=480.0 get_rps=2.0 upload_interval=10.0 burst=0 image_px=64
# seed: total=1 ok=1 [201=1] p50_ms=186.2 p95_ms=186.2 max_ms=186.2
# view: total=960 ok=956 [302=956 503=4] p50_ms=13.2 p95_ms=30.8 max_ms=350.6
# upload: total=47 ok=47 [201=47] p50_ms=56.0 p95_ms=107.2 max_ms=249.2
# verify_status: total=48 ok=48 [200=48] p50_ms=11.2 p95_ms=16.1 max_ms=20.2
# verify_view: total=48 ok=48 [302=48] p50_ms=11.2 p95_ms=15.3 max_ms=34.5
# failure window: t=193.258..195.259 duration_s=2.001 failed_requests=4
# data check: PASS (failed verify rows=0)
```

| Run | GETs total / failed | Uploads total / failed | Failure windows (duration s, failed requests) | Error type | GET p50 / p95 ms outside the window | Data check |
|---|---|---|---|---|---|---|
| 1a-1…3 (2026-11-29) | 960 / 5 each | 47 / 0–1 | 1 window: 2.5 s, 5–6 | 503 (one `ReadTimeout`) | 12.3–12.6 / 24.9–28.9 | PASS |
| **1a-R** | 960 / 4 | 47 / 0 | 1 window: **2.001 s, 4** | 4× view 503 (`UF`) | 13.2 / 30.6 (n=951) | PASS (48/48) |

The first request on the new pod took 66 ms (before: 196–467 ms). It came after the pod's
first `/readyz`, which had already fetched the storage token (design-verified inference).
`ready_after_s` was 10.7–479.8 s; as in section 3 that is time to the end-of-run check, not
processing time.

### 4. PromQL evidence

Instant totals over the last 584 s at 19:52:35 (Job created 19:43:23, so the whole run),
from `promql-total-*.json` (verified). `increase()` extrapolates, hence the fractions.

| Query | Result |
|---|---|
| Edge `sum by (class) (increase(envoy_http_downstream_rq_xx{…https-10443}[584s]))` | 2xx 99.9, 3xx 1033.9, 4xx 0, **5xx 4.11** |
| api `sum by (status_class) (increase(http_requests_total{namespace="gyazo"}[584s]))` | 2xx 52.8, 3xx 1065.6, 4xx 0, **no 5xx series** |
| `sum by (result) (increase(worker_jobs_total[584s]))` | ok 50.8; error, poison, invalid, malformed, deleted 0 |
| api 5xx ratio (range) | empty result: no 5xx series |
| `min_over_time(kube_deployment_status_replicas_available{deployment="api"}[1m])` (range) | 1 at every 30 s step: the 4 s gap is invisible at this resolution |
| `kube_pod_status_ready{condition="true", pod=~"api-.*"}` (range) | only the value 1 for both pods: same blind spot |

The edge saw the 4 failures (4.11 against 4 in the CSV); the api saw none, as in 2026-11-29.
One unexplained difference: the api counted about 53 2xx against the edge's about 100 (the
CSV has 48 uploads with 201, including the seed, and 48 status checks with 200 = 96). The 3xx
totals agree within about 3 %. Not investigated here (untested; follow-up 5).

No dashboard screenshots are archived with this run (the script does not take them; README
rule P5 is open for this run).

### 5. Recovery time

| Measure | 2026-11-29 (min / median / max) | 1a-R | Source |
|---|---|---|---|
| Client failure window (s) | 2.5 / 2.5 / 2.5 | **2.001** | csv |
| Failed requests | 5 / 5 / 6 | **4** | csv |
| T_kill → first failure (s) | 1.6 / 1.9 / 2.1 | 2.664 (about 1.3 from the actual delete) | local→csv |
| Replacement created → Ready (s, both [k8s]) | 11 / 12 / 12 (02:10:54→02:11:06, 02:29:20→02:29:32, 02:42:36→02:42:47) | **4** (19:46:37→19:46:41) | k8s |
| T_kill → Ready (s) | 12.2 / 12.7 / 12.7 | **5.3** (about 4.0 from the actual delete) | watch / k8s |
| New pod listening → Ready (s) | 8.5–9.3 (1a-2 only: uvicorn running 02:29:23.50, Ready 02:29:32, first `/readyz` 200 02:29:32.79) | **0.9** (19:46:40.247 → first `/readyz` 200 at 41.131, Ready seen 41.14 [node]) | log, watch |

Created → Ready is the fairest comparison, because both ends come from the API server's clock
in both runs.

### 6. Verdict

Using the plan's pre-registered rules, including "partially confirmed" for outcomes between
the predicted and the refuted ranges.

| ID | Prediction (short) | Result | Evidence |
|---|---|---|---|
| H1a-R.1 | ≤ 4 failed requests (1–3 expected), each window ≤ 1.0 s, all sent T+1.5–6 s | **Partially confirmed.** 4 failed requests (exactly 4 is listed as partial) in one window of 2.001 s (over 1.0 s and under 2.5 s: partial). All sent T+2.664–4.164 s, inside the range. Refutation criteria (≥ 5 failures, a window ≥ 2.5 s) not met. The window is long because Envoy picked the new pod four times in a row; the old pod served the next two requests, so a pod was serving throughout. | csv summary and failed rows, Envoy access log (verified) |
| H1a-R.2 | No failure sent T+12–20 s if Ready ≤ T+10 s | **Confirmed.** Ready at T+5.3 s; no failure after T+4.164 s; Envoy sent nothing to the old pod after 19:46:40.974 (T+5.17), 11 s before its SIGTERM. | csv, Envoy access log (verified) |
| H1a-R.3 | Every failure an Envoy 503 `UF` to the new pod's IP; no timeout | **Confirmed.** 4 of 4: `503`, flag `UF`, `upstream_host` 10.244.0.164:8000 (the new pod), details `remote_connection_failure`, `delayed_connect_error: Connection refused`, duration 0 ms, all sent before the new uvicorn listened (19:46:40.247). No `UH`, no 503 without an upstream, no `ReadTimeout`. **The panic-mode model holds:** Envoy routed to not-Ready endpoints when none was Ready, the old (terminating) and the new (not yet listening) alike. | `envoy-access-window.jsonl`, `envoy-access-window-counts.txt` (verified) |
| H1a-R.4 | Delete → Ready 4–9 s; first `/readyz` ≤ 2 s after the first startup `/healthz` 200 | **Confirmed.** T → Ready 5.3 s (about 4.0 s from the actual delete; created → Ready 4 s). First startup `/healthz` 200 at 19:46:40.904, first `/readyz` 200 at 19:46:41.131: **0.23 s**. So the kubelet ran the readiness probe right after the startup probe passed (the D-049 claim, now verified). | watch, k8s conditions, api log (verified) |
| H1a-R.5 | Killing at T+0–1 s; `Shutting down` T+15–16.5 s; exit 0 by T+18 s; `DELETED` by T+20 s; endpoint order as modelled | **Partially confirmed.** `Shutting down` at T+16.363 s, exit code 0 (`Completed`, finishedAt 19:46:52), `DELETED` at T+17.42 s, no SIGKILL. EndpointSlice: old `terminating` at T+1.3 s (≤ 1.5), new endpoint at T+2.5 s (≤ 3), new `ready=true` at T+5.3 s (with the condition), old endpoint gone by T+17.0 s (≤ 20). Only the `Killing` event, at 19:46:37 = T+1.2–2.2 s, is outside its predicted T+0–1 s, because the delete reached the API server about 1.3 s after T_kill (section 2). No refutation criterion met. | api log, watch, events (verified) |
| H1a-R.6 | No data loss, worker unaffected, no 429 | **Confirmed.** `data check: PASS`, Job exit code 0, 47/47 uploads 201 plus the seed, 48/48 status and view checks; worker restarts 0 before and after; `worker_jobs_total` non-ok 0; no 429. | csv, `run.log`, `end-state.txt`, PromQL (verified) |
| H1a-R.7 | api no 5xx; edge 5xx ≈ CSV count ±2 | **Confirmed.** api: no 5xx series. Edge: 5xx increase 4.11 against 4 in the CSV. | `promql-total-*.json` (verified) |

How the model's steps compared (verified from the timeline): step 1, no failures while only
the old pod existed (it served until T+5.17); step 2, new endpoint at T+2.5 s (predicted 2–3)
and its requests refused; step 3, uvicorn listening at T+4.44 s (predicted 4.2–4.6); step 4,
Ready at T+5.3 s (predicted 5–8); step 5, SIGTERM at T+16.4 s with no traffic going there.
The only miss is the split: about half of the pre-listen requests were expected to go to the
new pod (1–3 failures), and all four did. With an even split the chance of 4 out of 4 is
1 in 16. One run can't tell bad luck from a bias in Envoy's least-request choice (untested).

### 7. Lessons

- **The preStop moved the outage from the old pod to the new one** (verified). Before, the
  old uvicorn exited about 1 s after the delete and nothing listened. Now the old pod serves
  until the replacement is Ready, and its stop costs nothing (H1a-R.2, R.5).
- **The startup probe fixed recovery, not the gap** (verified). Ready now comes 0.9 s after
  uvicorn listens (before: 8.5–9.3 s), so created → Ready went from 12 s to 4 s. The
  client window barely changed (2.5 → 2.0 s, 5–6 → 4 failures), because the remaining
  failures happen *before* the new pod listens, and readiness can't help with that while
  Envoy is in panic mode (results section 6, now confirmed by `UF` to the new pod's IP).
- **The last gap is Envoy picking a pod that isn't listening yet** (verified effect;
  mechanism verified from the flags). A retry on connect failure would send each refused
  request to the other host, which was still serving: design-verified that this would
  remove the window. `connect-failure` retries are safe for uploads too, because the request
  never reached the api. A second replica would also close it, at a cost.
- **kubectl on Windows is slow to act** (verified): the delete reached the API server about
  1.3 s after T_kill. Times taken on the orchestrator's machine before a kubectl call are
  early by that much. The cluster-side marks (preStop end − 15 s, `deletionTimestamp` −
  grace, the watch) pinned the real moment; future scripts should report times relative to
  those.
- **The edge counter is good enough at this scale** (verified): 4.11 against 4. The api
  counter still sees nothing, as in 2026-11-29.
- **30 s metrics can't see a 4 s replacement** (verified): `replicas_available` and
  `kube_pod_status_ready` showed no dip.

### 8. Follow-ups

| # | Follow-up | Owner | Trigger |
|---|---|---|---|
| R1 | Envoy Gateway retry for the api route on connect failure (`BackendTrafficPolicy` retry, `connect-failure` / refused; check the v1.10 field names first), then one more 1a run to show 0 failures. This is a `deploy/edge` change: posture and review as usual, no cost. | researcher (fields), orchestrator proposes; owner decides | Next `deploy/edge` change, or before calling the restart fix done |
| R2 | 2 api replicas + PDB stays a cost decision (follow-up 2 above, unchanged). With R1 it may not be needed for a pod delete. | owner | After R1's re-run |
| R3 | Run scripts: report fault times relative to a cluster-side mark (preStop end − sleep, `deletionTimestamp` − grace) and log the kubectl call's duration; the plan's "T is 0.2–0.6 s early" was wrong by about 0.7–1.1 s. | orchestrator | Next experiment script |
| R4 | Plan figures that are stale after the review changes (results-side note; plan.md is not edited after the run): the "residual error about ±0.5 s" in the hypotheses intro (about line 443); "±0.15 s (skew)" and "0.2–0.6 s after T_kill" in "Clocks and T" (about line 522; the skew error became ±0.2 s with the Envoy-redirect method, and T was 1.3 s early); the dry run's "skew +701 ms (±123 ms)" (about line 544), measured with the old uvicorn-header method. The verdicts above use the measured values, not those figures. | orchestrator | None: recorded here |
| R5 | api 2xx counter (≈ 53) lower than the edge's (≈ 100) and the CSV's (96) over the run, while 3xx agree: find out which responses the api doesn't count (route labels, or the old pod's last counts). | orchestrator | Next SLO or dashboard change that uses api 2xx |
| R6 | Remove the load templates (`kubectl delete -k deploy/manifests/experiments`) or keep them for R1's re-run. Deleting is a deletion and needs the owner's approval. | owner decides | After R1 is decided |
| R7 | Dashboard screenshots for this run were not taken by the script (README rule P5). | orchestrator | Next run (add to the script's closing message or take by hand) |
