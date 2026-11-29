# Experiment 1: kill pod — results

Status: **run 2026-11-29 (UTC), written up.** Plan: [plan.md](plan.md). Method: D-035.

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
