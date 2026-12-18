# Experiment 1: kill pod (M3)

Status: **run 2026-11-29; results in [results.md](results.md).** Method decision: D-035. The
hypotheses below are unchanged since the run; surprises are recorded in the results. A
single 1a re-run after the M5 restart fix (D-049), planned in
[Re-run after D-049](#re-run-after-d-049-2026-12-18) at the end, ran on 2026-12-18:
[results](results.md#re-run-after-d-049-2026-12-18) (4 failed requests in 2.0 s, Ready 4 s
after creation; its hypotheses are unchanged since the run).

Two variants, run separately, each approved by the owner:
- **1a: delete the api pod** while steady load runs through the public gateway.
- **1b: delete the worker pod** while it holds a batch of received jobs.

The system has one replica of each by design (one D2s_v6 node, D-033; no
PodDisruptionBudget). So this experiment measures the **baseline cost of a single-replica
restart**, not redundancy. M5/M6 may add replicas and a PDB; re-running 1a then shows what
they buy. (AWS equivalent: deleting the only pod behind an ALB target group on EKS, or the
`aws:eks:pod-delete` action in AWS FIS.)

## 1. Hypotheses

All numbers come from the manifests and code at main `82c4f73`. Each item is checked
separately in `results.md`.

### 1a: api pod deleted under load

What happens, step by step (design-verified from the config, not observed):
1. `kubectl delete pod` sets the deletion timestamp. The EndpointSlice marks the endpoint
   not ready at once, and the kubelet sends SIGTERM. uvicorn stops accepting, finishes
   in-flight requests and exits (grace period: the default 30 s; it should take < 1 s).
2. The ReplicaSet creates the replacement at once. It schedules on the same node (50m CPU
   request) and the image is cached (`IfNotPresent`, pinned by digest), so there is no pull.
   Capacity, in the scheduler's view (`kubectl describe node` "Allocated resources", D-033
   correction): about 1790m of 1900m requested, so about 110m free. Worst case during a kill
   is about 1790m + 25m (load Job) + 50m (the replacement pod, while the terminating pod's
   request is still counted) = about 1865m, leaving about 35m. It fits, but the margin is
   thin: pre-flight requires at least 75m free (section 4), and a Pending pod aborts the run
   (section 6).
3. The Secrets Store CSI driver mounts `owner-api-key` from Key Vault (about 1–5 s), then
   uvicorn imports FastAPI and the Azure SDK under a 500m CPU limit (about 2–5 s).
4. Readiness probe `/readyz`: no `initialDelaySeconds`, `periodSeconds: 10`,
   `timeoutSeconds: 5`, `failureThreshold: 3`. The first probe runs somewhere between 0 and
   `periodSeconds` (10 s) after the container starts: the kubelet jitters the start of each
   probe worker (per kubelet behaviour, not re-verified). If it runs before uvicorn listens,
   it fails, and the next one comes 10 s later. A probe that reaches the app pings storage,
   including the first Entra token fetch; if that takes over 5 s, the probe after it
   (another 10 s) is the first success.
5. Envoy Gateway sees the ready endpoint and pushes it to the proxy (about 1 s).

Expected: Ready about 12–20 s after the delete (worst plausible case about 30 s: an early
first probe that fails, then a second that times out on the token fetch, then a third that
succeeds). Liveness has the same timing with `failureThreshold: 3`, so it
can't restart the new pod unless startup takes over about 30 s.

| ID | Prediction | Refuted if |
|---|---|---|
| H1a.1 | Requests fail at the edge from about the moment of the delete until the new pod is Ready. Envoy has no healthy upstream, so the client gets **HTTP 503 from Envoy, not connection errors** (the proxy itself stays up). | Failures are not 503s (e.g. timeouts or resets), or there are no failures at all (then Envoy kept using the terminating endpoint: record it, the outage is shorter than modelled) |
| H1a.2 | **Client-observed failure window ≤ 30 s** (`load.py` "failure window" line), expected 12–20 s. About 25–40 failed GETs at 2 GET/s, plus 1–3 failed uploads. | Window > 30 s, or more than one window |
| H1a.3 | **Kubernetes recovery ≤ 30 s**: the new pod's `Ready` condition time minus the delete time. | > 30 s, or a restart of the new pod (`restartCount` > 0) |
| H1a.4 | **No data loss:** every upload that got 201, before, during or after the kill, reaches `status=ready` and `/i/<id>` returns 302 (`load.py` "data check: PASS", exit code 0). | Any 201 upload that doesn't verify |
| H1a.5 | **The worker is unaffected:** no worker restart, `worker_jobs_total{result=~"error\|poison\|invalid\|malformed"}` does not increase. | Any of those increases, or the worker restarts |
| H1a.6 | **The api's RED dashboard does not show the outage as errors.** The 503s come from Envoy, so `http_requests_total` never counts them. It shows a dip in request rate and a new `pod` series instead. | The dashboard's 5xx ratio rises during the outage (that would mean the api itself returned 5xx) |

H1a.6 is a prediction about the monitoring, not the app. If it holds, the M3 dashboard
can't see the user-facing outage, and the M4 SLO has to be measured at the edge (follow-up).

### 1b: worker pod deleted while holding a batch

Facts from `app/worker/gyazo_worker/worker.py` and `deploy/manifests/worker.yaml`:
- `receive_messages(max_messages=8, visibility_timeout=60)`. `JOB_VISIBILITY_TIMEOUT` is
  unset in the manifest, so the code default of **60 s** applies.
- `MAX_ATTEMPTS = 5`. A job is poison when `dequeue_count > 5` before work, or when it
  fails with `dequeue_count >= 5`.
- On SIGTERM, `Stopper` lets the **current** job finish, then the loop breaks. The rest of
  the received batch is never handled: those messages stay invisible until 60 s after
  they were received, then any worker can receive them again (`dequeue_count` becomes 2).
- `terminationGracePeriodSeconds: 30`. No probes, so a new worker starts working as soon
  as Python starts (about 3–8 s). It polls every 2 s when idle.
- Processing is idempotent: the thumbnail upload uses `overwrite=True`, the record update
  is a merge.

Setup: scale the worker to 0, upload 8 large images (seed + 7, 6000×6000 PNG, 36 MP, under
the 40 MP cap from D-020) so one receive call gets all 8, scale back to 1, and delete the
pod as soon as its log shows the first `processed id=` line.

Timing risk (measured locally, 2026-11-28): `make_png(…, 6000)` gives a 117 KB PNG in
0.76 s inside the smoke image (1 CPU, 512 MiB, read-only root); `ThumbnailProcessor`
handles it in 0.1–0.2 s on the owner's laptop. A solid image decodes fast, so on the pod a
job is probably dominated by its four storage calls (download, thumbnail upload, record
merge, message delete), a few hundred ms. A batch of 8 may take only 2–5 s, and the delete
has to land inside it. Expected: a few jobs stranded, but the run can be inconclusive
(H1b.2). If it is inconclusive twice, the owner chooses between a hard-kill variant
(`--grace-period=1`, which can also strand the job in progress and so tests idempotency) and
accepting the result as is.

| ID | Prediction | Refuted if |
|---|---|---|
| H1b.1 | **All 8 images reach `status=ready` within 120 s of the delete** (60 s visibility + about 10 s new pod + up to about 8 × 2 s processing, with margin). | Any image not ready 120 s after the delete, or `failed` |
| H1b.2 | **The visibility-timeout path is exercised:** at least one image becomes ready ≥ 60 s after the first receive (its job was stranded). If every image was processed before the kill, the run is **inconclusive**, not confirmed, and is repeated. | (inconclusive, see left) |
| H1b.3 | **No poison, no errors, no duplicates.** Primary evidence: the worker logs. `processed id=` lines in the old pod's log + the new pod's log = **8**, each image ID once. The current job finishes on SIGTERM, so no job is processed twice. Secondary: `increase(worker_jobs_total[...])` shows `ok` ≤ 8 and `error` = `poison` = `invalid` = `malformed` = 0. `ok` may read below 8 for a harmless reason: the old pod's last counts are lost if it processed jobs after its last scrape (30 s interval) and terminated before the next. | Log count ≠ 8, or an image ID processed twice (a duplicate: harmless because idempotent, but it refutes "the current job finishes"); any non-ok result in the logs or in Prometheus; Prometheus `ok` > 8 |
| H1b.4 | **The api is unaffected:** no failure window in the `load.py` output; the GET success rate is 100 %. | Any failed GET or upload |

## 2. Steady state and how it is measured

Steady state: 2 GET/s of `/i/<seed>` return 302, uploads return 201, the api p95 latency is
stable, and the worker keeps up (queue depth near 0, `ok` jobs only).

### Primary evidence: client-side CSV from `scripts/load.py`
An **open-loop** load generator: requests are sent on a fixed schedule whatever happens to
earlier ones, so an outage shows up as failed rows. (A closed loop, where each request waits
for the previous one, sends fewer requests during an outage and hides it: "coordinated
omission".) One CSV row per request on stdout:

`ts` (UTC, ms), `t` (s since start), `kind` (`seed`, `view`, `upload`, `upload_skipped`,
`verify_status`, `verify_view`), `seq`, `status`, `error` (exception class only), `latency_ms`,
`ok`, `detail`.

At the end it prints `# ` summary lines: counts per kind and outcome, p50/p95/max latency,
each **failure window** (first failed request to the next success) and the **data check**
(every 201 upload reaches `ready` and its view returns 302). No key and no image IDs are
ever printed.

It runs **in the cluster** as a Job (D-035), so the owner key stays in Key Vault + the CSI
mount, as for the smoke test (D-030). Two templates in `deploy/manifests/experiments`:

| CronJob template | Variant | Load |
|---|---|---|
| `load-steady` | 1a | seed, then 480 s of 2 GET/s + 1 upload every 10 s (6/min + seed ≤ client cap 8/min < gateway 10/min) |
| `load-burst` | 1b | seed + 7 uploads of 6000×6000 PNG, then 300 s of 2 GET/s, no further uploads |

Optional cross-check (no key): `python scripts/load.py https://<host> --target index
--upload-interval 0 --duration 480 > outside.csv` from the owner's machine. It GETs `/`
(served by the api) through the **Azure load balancer**, which the in-cluster Job skips
(Cilium translates the public IP to the Envoy pod inside the cluster, D-030).

### Secondary evidence: managed Prometheus (dashboard `gyazo RED`)
The dashboard panels use `$__rate_interval` (at least 4 × the 30 s scrape interval = 2 min).
For the experiment, run these in the portal's Prometheus explorer over the run window,
with a 30 s step:

```promql
# Request rate by status class (api-side; Envoy's 503s are not here, see blind spots)
sum by (status_class) (rate(http_requests_total[1m]))
# Error ratio (dashboard panel "Error ratio (5xx / all)")
sum(rate(http_requests_total{status_class="5xx"}[2m])) / sum(rate(http_requests_total[2m]))
# p95 latency per route (dashboard panel "Latency p50 / p95 / p99 by route")
histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[2m])))
# Worker jobs by result over the whole run (set the range to the run length)
sum by (result) (increase(worker_jobs_total[15m]))
# Queue depth (dashboard panel "Queue depth")
max(worker_queue_depth)
# A new process started (one series per pod; the new pod appears, the old one stops)
process_start_time_seconds{namespace="gyazo"}
# Scrape target health per pod
up{namespace="gyazo"}
# Deployment availability from kube-state-metrics (check it exists first, pre-flight 7)
min_over_time(kube_deployment_status_replicas_available{namespace="gyazo"}[1m])
```

Counter resets: the new pod starts its counters at 0 under a new `pod` label, and the old
pod's series just stops. `rate()` and `increase()` handle resets and `sum` adds the series,
so the queries above stay correct across the kill.

### Tertiary evidence: Kubernetes
Event and condition timestamps from the API server (1 s resolution): the `Killing` event,
the new pod's `creationTimestamp`, `PodScheduled`, `ContainersReady` and `Ready` transition
times, and the worker's log lines (`shutdown requested`, `processed id=`).

## 3. Blind spots

- **Scrape interval 30 s.** A 15 s outage falls between two scrapes, and `rate()` over 1–2
  min smooths it into a small dip. Prometheus can show *that* something happened, not
  *how long* it lasted. The client CSV is the primary evidence for duration.
- **The api never sees Envoy's 503s.** The RED metrics count requests the api handled. While
  no api pod is ready, requests stop at Envoy, so the api-side error ratio stays at 0.
  Envoy's own metrics are not scraped (no PodMonitor for the proxy). This is H1a.6.
- **The old pod's last counts can be lost.** Whatever it counted after its last scrape
  (up to 30 s) disappears with the pod. That only affects the totals for the kill minute.
- **Single replica by design.** There is nothing to fail over to, so any outage here is
  expected; the experiment measures its length and side effects.
- **Clocks.** The CSV uses the node's clock, kubectl events the API server's, and the
  orchestrator's `date -u` the laptop's. All are NTP-synced, but they are compared at
  about 1 s accuracy, never finer.
- **The in-cluster Job skips the Azure LB** (D-030). The optional outside run covers it
  for GETs.
- **The load pod shares the node.** It requests 25m CPU (limit 500m, or 1 core for the
  burst variant while it builds the large images). At 2 GET/s it is idle most of the time.
- **Unknown: Envoy Gateway and terminating endpoints.** If EG keeps routing to a
  terminating pod while no other endpoint exists, the window starts later than the
  delete. The CSV shows which.

## 4. Preconditions and pre-flight checks

Before asking for approval:
1. This plan reviewed (reviewer subagent) and merged; auditor sign-off.
2. A `gyazo-smoke` image that contains `load.py`: done, built by `build.yml` run 46212944836
   (main b5698f3) and pinned by digest (`sha256:7612eb03…`) in both
   `deploy/manifests/experiments/kustomization.yaml` and `deploy/manifests/smoke`. Not yet
   pulled or run on AKS (untested).
3. The production Let's Encrypt certificate in place: `load.py` verifies TLS.
4. **Smoke re-run on the new image (approval):** `kubectl apply --dry-run=server -k
   deploy/manifests/smoke`, then `kubectl apply -k deploy/manifests/smoke` (updates the smoke
   CronJob to `sha256:7612eb03…`), then one smoke Job (`kubectl -n gyazo create job
   smoke-<ts> --from=cronjob/smoke`). Pass: the image pulls and the smoke Job passes 15/15.
   (That `load.py` is in the image is proven when the first load Job starts.) Wait until the
   smoke Job has finished before any load Job: its 25m request counts against the margin.
5. `$SCRATCH` = the orchestrator session's scratchpad directory (outside the repo). Worker
   logs (they contain image IDs) go only there.

Read-only checks right before the run (no changes; output goes in `results.md`):

```bash
kubectl -n gyazo get deploy,pods -o wide                # api 1/1, worker 1/1, all Running
kubectl get pods -A --field-selector=status.phase=Pending   # none (D-033 capacity)
kubectl describe node | grep -A8 "Allocated resources"  # scheduler view (incl. init containers
                                                        # and overhead), not container sums:
                                                        # allocatable CPU minus requests >= 75m
                                                        # (25m load Job + 50m surge pod), else stop
kubectl -n edge get certificate gyazo-tls                # READY=True, production issuer
kubectl -n gyazo get cronjob smoke load-steady load-burst    # exist, SUSPEND=True
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api \
  -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}'   # baseline restarts
# 7. In the portal: kube_deployment_status_replicas_available{namespace="gyazo"} returns data
#    (the add-on's default kube-state-metrics keep list may not include it; if not, drop
#    that query and rely on the Kubernetes timestamps).
```

Also: the cluster is Running, and no other Job (smoke, another load run) is running. Run the
capacity line before **each** run and record its output each time, not once.

**Time budget:** the nightly `aks-power` stop runs at 06:17 UTC (cron `17 6 * * *`,
D-025). Rule: do not start a run (or 1b) with less than 60 minutes left before 06:17 UTC.
A stop mid-run would look like an outage in the CSV; if a run is cut off, discard it and
re-run on another day. Skipping or moving the nightly stop needs owner approval.

## 5. Method

The orchestrator runs these after the owner approves. Steps that change the cluster are
marked **(approval)**. Waits use the Monitor tool, never a foreground `sleep`.

### 5.0 Install the load templates once (approval)
```bash
kubectl apply --dry-run=server -k deploy/manifests/experiments
kubectl apply -k deploy/manifests/experiments
```

### 5.1 Variant 1a: delete the api pod (approval for the run and for the delete)
```bash
RUN=1a-$(date -u +%Y%m%dT%H%M%SZ)
JOB=load-steady-$(date -u +%s)
kubectl -n gyazo create job "$JOB" --from=cronjob/load-steady                    # (approval)
kubectl -n gyazo wait --for=condition=Ready pod -l job-name="$JOB" --timeout=120s
kubectl -n gyazo logs -f "job/$JOB" > "experiments/01-kill-pod/data/$RUN.csv" &  # stream the CSV

# Baseline: wait until the CSV shows t >= 180 (3 minutes of steady state).
# Check the baseline: no failed rows so far, no 429s. If not clean, abort (section 6).

date -u +%Y-%m-%dT%H:%M:%S.%3NZ                    # T_kill on the orchestrator's clock
kubectl -n gyazo delete pod -l app.kubernetes.io/name=gyazo-api --wait=false     # (approval)
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api -w &               # watch
kubectl -n gyazo rollout status deployment/api --timeout=300s
date -u +%Y-%m-%dT%H:%M:%S.%3NZ                    # rollout complete

# Timestamps for the timeline:
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api -o jsonpath=\
'{range .items[*]}{.metadata.name} created={.metadata.creationTimestamp} {range .status.conditions[*]}{.type}={.lastTransitionTime} {end} restarts={.status.containerStatuses[0].restartCount} node={.spec.nodeName}{"\n"}{end}'
kubectl -n gyazo get events --sort-by=.lastTimestamp | tail -40
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker \
  -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}'          # H1a.5

# Let the Job finish (480 s load + verify), then:
kubectl -n gyazo wait --for=condition=Complete "job/$JOB" --timeout=600s
tail -20 "experiments/01-kill-pod/data/$RUN.csv"   # summary lines; exit code via job status
```
Then run the PromQL from section 2 over `[job start, job end]` and take dashboard
screenshots of the API and Worker rows.

Repeat 1a **three times** (separate approvals or one approval for "three runs"), at least
5 minutes apart, so the recovery time is a small distribution rather than one number.

### 5.2 Variant 1b: delete the worker pod mid-batch (approval for each change)
```bash
RUN=1b-$(date -u +%Y%m%dT%H%M%SZ)
JOB=load-burst-$(date -u +%s)
kubectl -n gyazo scale deployment/worker --replicas=0                             # (approval)
kubectl -n gyazo wait --for=delete pod -l app.kubernetes.io/name=gyazo-worker --timeout=120s
kubectl -n gyazo create job "$JOB" --from=cronjob/load-burst                      # (approval)
kubectl -n gyazo logs -f "job/$JOB" > "experiments/01-kill-pod/data/$RUN.csv" &
# Wait until the CSV has the seed and 7 upload rows, all 201 (queue now holds 8 jobs).

kubectl -n gyazo scale deployment/worker --replicas=1                             # (approval)
POD=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o name | head -1)
kubectl -n gyazo wait --for=condition=Ready "$POD" --timeout=120s
# Worker logs contain image IDs: keep them in the session scratchpad ($SCRATCH), never in
# the repo; record only counts and times. Stream the old pod's log now, it is gone after
# the delete.
kubectl -n gyazo logs -f --timestamps "$POD" > "$SCRATCH/worker-old.log" &
# Wait (Monitor) until worker-old.log contains the first "processed id=" line, then at once:
date -u +%Y-%m-%dT%H:%M:%S.%3NZ                    # T_kill
kubectl -n gyazo delete "$POD" --wait=false                                        # (approval)
kubectl -n gyazo rollout status deployment/worker --timeout=300s
NEW=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o name \
  | grep -v "^$POD$" | head -1)                     # the replacement, not the terminating pod
kubectl -n gyazo logs -f --timestamps "$NEW" > "$SCRATCH/worker-new.log" &
kubectl -n gyazo wait --for=condition=Complete "job/$JOB" --timeout=900s
```
Count in the logs: jobs processed by the old pod before `shutdown requested`, jobs
processed by the new pod (old + new must be 8, no ID twice; this is the primary evidence
for H1b.3), and the time of each `processed id=` relative to T_kill. Then cross-check with
`sum by (result) (increase(worker_jobs_total[15m]))`: `ok` ≤ 8 (it can read low if the old
pod's final counts were never scraped), all other results 0.

If the old pod processed all 8 before the delete took effect (H1b.2 inconclusive), repeat
once; the scale-to-0 step makes a repeat cheap.

### 5.3 Clean up (approval)
```bash
kubectl -n gyazo get deploy api worker            # both 1/1 (replicas back to the manifest)
kubectl diff -k deploy/manifests                   # no drift from the experiment
kubectl delete -k deploy/manifests/experiments     # remove the load templates
```
The uploaded test images (about 48 small PNGs per 1a run, so about 150 for three runs, and 8 large ones; synthetic solid colours) stay
in storage like every other image until a retention policy exists (M4 known gap). Deleting
them is a data deletion and is not part of this experiment.

## 6. Abort criteria and rollback

Stop the experiment (`kubectl -n gyazo delete job "$JOB"`), then investigate, if:
- **The baseline isn't clean:** any failed row or any 429 in the first 180 s. Do not inject
  the fault on a system that is already unhealthy.
- **The replacement api pod is not Ready 5 min after the delete:** `kubectl -n gyazo
  describe pod`, events, `kubectl -n gyazo logs`. Then `kubectl -n gyazo rollout restart
  deployment/api` (approval). Record H1a.2/H1a.3 as refuted.
- **The public endpoint fails continuously for more than 2 min** (4× the hypothesis bound):
  same as above.
- **A pod goes Pending with `Insufficient cpu`** (D-033 headroom gone): stop, record; the
  autoscaler may add a node (cost), so tell the owner.
- **Any 429** in the CSV: the rate-limit arithmetic is wrong; stop and fix `load.py`.
- **1b: images still pending 5 min after the delete, or the worker doesn't come back:**
  `kubectl -n gyazo scale deployment/worker --replicas=1` (approval), check logs. The queue
  is durable (messages live 7 days by default), so jobs wait; nothing is lost by stopping.

Rollback is always "get back to the manifests": api and worker at 1 replica, `kubectl diff
-k deploy/manifests` empty.

## 7. Blast radius, safety and cost

- **Dev environment only** (`rg-gyazo-dev`, namespace `gyazo`). There are no other users,
  so the 15–30 s outage affects nobody.
- **Owner approval for each change:** installing the templates, each load Job, each pod
  delete, each scale, the clean-up.
- **No IAM changes:** the load Job reuses service account `smoke` and its Key Vault Secrets
  User grant (D-030, D-035). **No Terraform, no Azure resource changes.**
- **No data deletion.** Test uploads stay in storage (section 5.3).
- **The key stays in the cluster:** read from Key Vault by the CSI driver into the load pod.
  The load pod's egress is narrower than the smoke pod's (Envoy and the public IP only).
- **Cost:** the cluster is already running for M3; the experiment adds about 30 min of
  that time and a few MB of blob storage, well under $1. The Prometheus ingestion of an
  extra 2 req/s is negligible. If a second node gets added (abort criterion), it costs about
  $0.114/h until it scales down (D-033).

## 8. What to record

In `results.md` (template there):
- Approvals (quote the owner's words and time), the commit, the api, worker and smoke image
  digests.
- Pre-flight output (section 4).
- Timeline per run: T_kill, `Killing` event, new pod created, scheduled, containers ready,
  Ready, rollout complete, first and last failed request, first success after.
- The `load.py` summary lines per run, and the CSV in `data/`. The CSV carries
  sequence numbers only by design, but before committing any CSV, grep it for `X-API-Key`,
  `sig=` and 22-character image-ID-like tokens, and run gitleaks on the staged diff.
- PromQL outputs (values or screenshots) for the queries in section 2.
- Recovery time per run and the min/median/max over the 1a runs.
- Verdict for each hypothesis ID.
- Lessons and follow-ups (each with an owner and a trigger), plus the update to
  `docs/spec.md` "Milestone status" and the experiments index.

## Re-run after D-049 (2026-12-18)

**One run, not three.** The owner approved a single re-run of 1a in chat on 2026-12-18, to
measure the api restart fix from M5 (D-049; follow-up 1 in `results.md`). Section 5.1's
"repeat three times" does not apply. One run gives one number per measure, not a
distribution: the verdict compares it with the 2026-11-29 range (2.5 s window, 5–6 failed
requests, Ready after 12.2–12.7 s). 1b is not re-run. Everything above this section stays
as written for the 2026-11-29 runs. Results go in a new section of `results.md`.

### What changed since the first runs

From the chart at `main` 82e8c36 (`deploy/helm/gyazo`), checked against the live Deployment
on 2026-12-18 (`rerun-1a.sh check`, verified). The api image changed in #112 (base-image bump
and rebuild, `gyazo-api@sha256:55803342…`); the uvicorn command line is unchanged, so its
start-up time should be close to the first runs' (not re-measured).

| Setting | 2026-11-29 | Now |
|---|---|---|
| `preStop` | none | `sleep` 15 s (`api.preStopSleepSeconds`, run by the kubelet, no shell) |
| `terminationGracePeriodSeconds` | 30 | 45 (30 + the preStop) |
| `startupProbe` | none | `/healthz`, every 1 s, timeout 2 s, up to 60 failures |
| `readinessProbe` | `/readyz`, 10 s / 5 s / 3 | unchanged |
| Replicas, PDB | 1, none | 1, none (2 replicas is a cost decision, follow-up 2) |
| uvicorn `--timeout-keep-alive` | 5 s | 75 s (experiment 2 fix) |
| Edge | Envoy Gateway v1.10.0, no retry policy | unchanged (Envoy 1.40.2); the retry follow-up from D-049 is not done |
| Node CPU | 1900m allocatable, ~108m free | 3860m allocatable, 2472m requested, **1388m free** (2026-12-18 19:32 UTC) |
| Edge metrics | none | `envoy_http_downstream_rq_xx` (HTTPS listener) scraped by the edge PodMonitor |

### Model: what should happen after the delete

Times are from the delete (T). The step times come from the 2026-11-29 runs (results.md
section 2: replacement created T+0.7–1.2 s, sandbox ready T+1.7–2.2 s, uvicorn listening
about T+4.2 s in 1a-2, first client success after the window T+4.1–4.6 s). Envoy behaviour is
design-verified from the researcher's reading of Envoy Gateway and Envoy (results.md
section 6): not-ready and terminating endpoints stay in the cluster as `DRAINING`, and with
fewer than 50 % healthy hosts Envoy's panic mode balances over all of them.

1. **T+0 to 1 s.** The old endpoint becomes `ready=false, serving=true, terminating=true`.
   The kubelet starts the 15 s preStop sleep; uvicorn keeps listening and serving. Envoy has
   0 healthy hosts, so panic mode keeps sending to the old pod. **No failures** (before the
   fix it failed from T+1.6 s, when uvicorn had already exited).
2. **About T+2 to 3 s.** The replacement gets an IP and joins the EndpointSlice as not ready;
   Envoy Gateway pushes it (about 1 s). Panic mode now spreads requests over both pods.
   The new one refuses connections until uvicorn listens, so Envoy answers **503** for the
   requests it sends there (no retry policy).
3. **About T+4.2 to 4.6 s.** uvicorn listens on the new pod. From here both pods answer.
   The failure period of step 2 is about 1.1–2.6 s, and only about half of its requests go
   to the new pod: at 2 GET/s plus 1 upload per 10 s that is **about 1–3 failed requests**,
   scattered among successes (so possibly several short `load.py` windows, not one).
4. **About T+5 to 8 s.** The startup probe passes within 1 s of uvicorn listening. The
   kubelet then runs the readiness probe at once (D-049, from kubelet source, untested), and
   `/readyz` (storage ping, first Entra token) takes well under its 5 s timeout. The new pod
   is Ready; Envoy sees 1 healthy host of 2 (50 %, not under the panic threshold) and sends
   everything to it.
5. **T+15 s.** The preStop ends, the old pod gets SIGTERM, uvicorn exits in about 1 s, the
   endpoint leaves the slice. No traffic is going there any more: **no failures**.

Bad case (still plausible): if the first `/readyz` times out (slow first token fetch), the
next readiness check is about 10 s later, so Ready lands near T+15–16 s, when the old pod
stops. Panic mode then still includes the exiting old pod for 1–2 s: 1–2 more failures at
about T+15–17 s. That would refute H1a-R.4 and explain a failure under H1a-R.2.

### Hypotheses for the re-run

Checked separately in `results.md`. "Sent" times are the CSV `ts` (node clock) minus T on
the node clock, where T = the orchestrator's clock just before the DELETE call minus the
measured skew (see "Clocks and T" below; residual error about ±0.5 s).

| ID | Prediction | Refuted if |
|---|---|---|
| H1a-R.1 | **Fewer failures than before: at most 4 failed requests** (expected 1–3, 0 possible), each `load.py` failure window ≤ 1.0 s, all failed requests sent between T+1.5 s and T+6 s. About a 10 % chance one of them is an upload. | 5 or more failed requests, or any window ≥ 2.5 s (no better than 2026-11-29; a window that long would also mean no pod was serving, so the preStop did not keep the old one up) |
| H1a-R.2 | **The old pod's stop costs nothing:** no request sent between T+12 s and T+20 s fails, provided the new pod was Ready by T+10 s. | Any failure in that range with Ready ≤ T+10 s (Envoy still sent to the old pod after the new one was healthy, or the keep-alive close raced) |
| H1a-R.3 | **Every failure is an Envoy 503** for a request sent to the replacement before it listened: Envoy access log `response_code` 503 with flag `UF` (connection failure) and `upstream_host` = the new pod's IP. No client `ReadTimeout` or connection error. | Any non-503 failure; a 503 whose `upstream_host` is the old pod before its SIGTERM; a 503 with flag `UH` (no healthy upstream) or with no `upstream_host` (see below) |
| H1a-R.4 | **Ready sooner: delete → Ready 4–9 s** (expected about 6 s; before: 12.2–12.7 s). The new pod's first `/readyz` request comes ≤ 2 s after its first startup `/healthz` 200 (api log). | Delete → Ready ≥ 12 s, or ≥ 5 s between the first startup `/healthz` 200 and the first `/readyz` (the readiness check waited for its 10 s tick: the D-049 kubelet claim is wrong) |
| H1a-R.5 | **The old pod runs its preStop:** `Killing` event at T+0–1 s; uvicorn's `Shutting down` at T+15–16.5 s; container exits with code 0 by T+18 s; pod `DELETED` in the watch by T+20 s. EndpointSlice order: old endpoint `serving=true, terminating=true` within 1.5 s of T; new endpoint present (not ready) by T+3 s; new `ready=true` within 1 s of the Ready condition; old endpoint gone by T+20 s. | `Shutting down` before T+14 s (no preStop), exit code 137 (SIGKILL), or the pod still present at T+45 s. The EndpointSlice part is recorded, not a verdict, unless it contradicts the model above. |
| H1a-R.6 | **No data loss, worker unaffected** (as H1a.4 and H1a.5): `data check: PASS` and exit code 0; worker restarts unchanged; `worker_jobs_total` non-ok results do not increase; no 429. | Any of those |
| H1a-R.7 | **The api still sees no errors; the edge does:** no 5xx in `http_requests_total`; `increase(envoy_http_downstream_rq_xx{envoy_response_code_class="5"})` over the run equals the CSV's 503 count within ±2 (30 s scrapes, `increase()` extrapolates; other traffic at the edge is near zero, sole user). | Any api 5xx, or edge 5xx far from the CSV count (then the edge SLO numbers can't be trusted at this scale). Totals come from instant queries `increase(...[<run length>s])` at the end of the run, not by summing the 1 min range points (at a 30 s step they overlap and double-count) |

If H1a-R.1 holds with **0 failures**, record it as the fix working better than modelled and
step 2 refuted (Envoy did not send to the not-listening pod). If the bad case happens,
H1a-R.4 is refuted, and the extra failures near T+15 s are its consequence, not a separate
finding.

**What the Envoy flags mean for the model (H1a-R.3).** The model needs panic mode: Envoy
keeps routing to `DRAINING` hosts when none is healthy.
- `UF` (upstream connection failure) with `upstream_host` = the new pod's IP: the model holds;
  Envoy picked the not-listening replacement.
- `UH` (no healthy upstream), or a 503 with no `upstream_host`: Envoy had **no** host it would
  use, so panic mode did not apply and `DRAINING` hosts were excluded. That refutes the model
  behind steps 1–2 and the results.md section 6 explanation; the failures then mean the
  endpoints were dropped, not that the new pod was picked too early. A retry policy would
  not help; a second replica would.
- `UC` / `URX` or a reset with `upstream_host` = the old pod before T+15 s: the old pod
  closed connections early (preStop not effective, or a keep-alive race): refutes H1a-R.5
  in spirit even if the timings look right.

**Between "predicted" and "refuted".** Some outcomes fall in neither column. They are
recorded as **partially confirmed**, with the number, and no follow-up is opened for them
alone:
- H1a-R.1: a window over 1.0 s and under 2.5 s, or exactly 4 failures (1–3 expected); 0–3
  failures with every window ≤ 1.0 s is confirmed.
- H1a-R.4: delete → Ready 9–12 s, or 2–5 s between the first startup `/healthz` 200 and the
  first `/readyz`.
- H1a-R.5: `Shutting down` at T+14–15 s or T+16.5–18 s (inside the clock error); exit after
  T+18 s but before T+45 s without SIGKILL.
- H1a-R.7: edge 5xx count off by 3–5 from the CSV.

### Steady state and gate

As in section 2: 2 GET/s of `/i/<seed>` return 302, 1 upload per 10 s returns 201. The
script gates the fault on the **last** baseline event: a CSV row with `t ≥ 185 s` (180 s
of baseline plus the 5 s client timeout, so every request sent before 180 s has its row;
`load.py` writes a row when a request ends). Clean means: no failed row, no 429, no
`# aborted` line, at least 340 views. Checked against the three 2026-11-29 CSVs cut at
t = 185 s: 390 rows, 371 views, 0 failed, 0 429s each (verified, 2026-12-18).

Extra blind spots for this run: the EndpointSlice and pod watch times are receive times on
the orchestrator's machine (sub-second, but include watch latency); Envoy's view of the
endpoints is not observed directly, only inferred from the access log's `upstream_host`;
the edge counter is per listener, not per upstream.

### Clocks and T

The predictions have edges 1.5 s apart, so a 1 s-resolution comparison is not enough.
- **Skew.** The script measures local minus node clock against the `Date` header of Envoy's own
  port-80 redirect (`http://<host>/`, 308; the HTTPS page's header comes from uvicorn, which
  refreshes it on an unaligned 1 Hz tick and so lags by up to 1 s). Envoy runs on the node
  whose clock also stamps the CSV and the Envoy access log. The header has 1 s resolution, so it polls until the second ticks over and takes the
  midpoint between the two requests: the reviewer saw a spread of about 0.16 s between samples on that route (2026-12-18), so the
  error is taken as ±0.2 s. Earlier figures below came from the uvicorn header and overstate
  the precision. It measures
  this in the pre-flight, where it must be ≤ 1 s (`MAX_SKEW_MS`), and again at the end; both
  go in `run.log`. On 2026-12-18 between 19:28 and 19:35 UTC the laptop was 0.04–0.70 s
  ahead of the node (five measurements; the last, 41 ms, after a jump of about 0.66 s in
  2 min, probably a Windows time sync). It moves, which is why it is measured at the start
  and the end; if the two differ by more than 0.3 s, the verdicts near an edge say so. If
  the limit trips, the owner resyncs the Windows clock (a system
  setting) or the run waits.
- **T.** Taken on the local clock **immediately before** the `kubectl delete` call
  (T_kill), with the time the call returned (T_done, logged as a delay). The API server
  handles the delete somewhere in between: kubectl.exe start-up on Windows puts it about
  0.2–0.6 s after T_kill. Times relative to T use T on the node clock (T_kill − skew).
- **Cluster-side cross-checks** (1 s resolution, API server clock): the old pod's
  `deletionTimestamp` minus the 45 s grace period, and the `Killing` event. The pod watch
  also records when the deletion was seen locally (receive time minus T_kill).
- **Residual error** of "sent at T+x": about ±0.15 s (skew) plus 0 to +0.6 s (T_kill is
  early), so a measured T+x may really be up to about 0.75 s earlier relative to the delete.
  A failure measured at T+1.0–1.5 s therefore counts as inside H1a-R.1's T+1.5 s edge;
  verdicts near an edge say so.

### Pre-flight

`bash experiments/01-kill-pod/rerun-1a.sh check` runs the section 4 list read-only and stops
on any failure: context `aks-gyazo-dev`; api 1/1 with exactly one pod, worker ready; no
unschedulable pod; the live api carries the chart's preStop, grace period and probe periods
(so the run really measures D-049); `kubectl describe nodes` Allocated resources leaves
≥ 75m CPU; `gyazo-tls` Ready; `cronjob/load-steady` exists, is suspended and runs the
chart's smoke digest (`values.yaml` `images.smoke`); NetworkPolicy `load`, service account
`smoke` and SecretProviderClass `smoke-owner-api-key` exist; no other Job running; Argo CD
`gyazo` Synced/Healthy and not syncing; clock skew to the node ≤ 1 s (above); time budget
(below); the Prometheus endpoint resolves. It also records the api and worker restart
counts (the baseline for H1a-R.6). In `run` mode all of this output goes into
`data/<run>/run.log`.

Dry run on 2026-12-18 19:32 UTC, after Argo CD rolled the api to the #112 image (verified):
everything passed except the two expected misses, `cronjob/load-steady` and NetworkPolicy
`load`, deleted on 2026-12-12. api `api-78d767d896-vkb8c` 0 restarts, worker 0, 1388m CPU
free, skew +701 ms (±123 ms), 644 min to the nightly stop, aks-power cron for 2026-12-18
already ran (12:36 UTC). A `smoke-postsync` Job (Argo CD's post-sync hook) had completed;
it is not running, so it does not block. Each Argo CD sync now starts one, which is one
more reason not to merge during the run.

**Load templates first** (D-038 class 3, from a clean checkout at `origin/main`):
`kubectl apply --dry-run=server -k deploy/manifests/experiments` then `kubectl diff -k …`,
then `kubectl apply -k deploy/manifests/experiments`. On 2026-12-18 the dry run created
four objects (CronJobs `load-steady`, `load-burst`, `load-sparse`, all suspended, and
NetworkPolicy `load`) and the diff showed only those four as new; the image is
`gyazo-smoke@sha256:7612eb03…`, the same digest as the chart's smoke CronJob (verified).
No template change is needed. Whether NetworkPolicy `load` fits class 3 is the
orchestrator's call: it adds egress only for pods labelled `gyazo-load` (DNS, the Envoy
proxy pods on 10443, the gateway's public IP on 443), selects no app pod, and matches the
live labels (`smoke` and the app policies select `gyazo-smoke`, `gyazo-api`,
`gyazo-worker`; the Envoy proxy labels and `172.169.202.160` are unchanged). If in doubt,
ask the owner.

Also: no merge that changes the api image or the chart during the run (Argo CD would roll
the api pod mid-run).

### Method

The orchestrator runs, in the background with a Monitor on its output (never a foreground
wait):

```bash
SCRATCH=<session scratchpad> OWNER_APPROVAL="<owner's words, UTC time>" \
  bash experiments/01-kill-pod/rerun-1a.sh run
```

The script (`set -euo pipefail`, a timeout on every wait, an `EXIT` trap):
1. Pre-flight as above, logged to `data/<run>/run.log`; then starts two watches into
   `data/<run>/`: api pods and the `api` EndpointSlice, each line stamped with its receive
   time.
2. `kubectl create job load-steady-<epoch> --from=cronjob/load-steady`; waits ≤ 120 s for
   the pod; streams the CSV (re-attaches if the stream drops; the final CSV is the Job's
   full log, fetched at the end); follows the old api pod's log into `$SCRATCH`.
3. Waits ≤ 305 s for the gate row (t ≥ 185 s), checks the baseline, stops if not clean.
4. Takes T_kill, runs `kubectl delete pod <old> --wait=false`, takes T_done, then writes
   T, the call's delay, the skew and the predicted absolute times (node clock) into
   `run.log` before reading any outcome (README rule P3).
5. Waits ≤ 300 s for a Ready replacement and ≤ 120 s for the old pod to be gone, checking
   the abort criteria on every poll; records pod condition times and worker restarts.
6. Waits ≤ 780 s for the Job to end (Complete or Failed).
7. Trap, always: deletes the load Job **only if it is still running**; records the end
   state; then events since the start (with `Killing`), the api lifecycle and probe lines
   (no request paths), the Envoy access log from T−10 s to T+40 s with paths redacted, the
   section 2 PromQL plus the edge counter over the run (`az rest` on the workspace query
   endpoint, as in experiments 4 and 5, after a 45 s scrape gap; run totals as instant
   queries, shapes as range queries), a timeline relative to T with the cluster-side
   cross-checks, the clock skew again, the `load.py` summary lines, and the hygiene grep
   from section 8 (also counts 22-character base62 tokens in every file, without printing
   them).

It changes nothing else: no rollout restart, no scale, no template apply or delete. Worker
logs are not read. Take the dashboard screenshots after it ends.

### Abort criteria

Section 6, the 1a items, unchanged. The script checks them itself and stops the load (the
trap deletes the Job): baseline not clean; replacement not Ready 5 min after the delete;
client failures continuous for more than 2 min; any pod unschedulable (tell the owner: the
autoscaler may add a node); any 429. A `rollout restart` after an abort still needs the
owner's approval. The pod delete itself needs no undo: the ReplicaSet replaces the pod.

### Time budget

The nightly stop is now the Logic App at **06:17 UTC** (D-052). Rule unchanged: no run with
less than 60 minutes left (the script checks it). The run takes about 12 minutes (about
10 s to start, 480 s of load, the verify phase, about 2 minutes of evidence capture). The
`aks-power` GitHub cron stays as a late backup and has run 6.6–20 h late, so the script
also checks that the scheduled run for the latest 06:17 has already happened; otherwise it
could stop the cluster mid-run. A cut-off run is discarded, not re-run without a new
approval.

### Afterwards

Leave the load templates in place (suspended, no cost) or remove them with
`kubectl delete -k deploy/manifests/experiments`, which is a deletion and needs the owner's
approval. Test uploads (about 48 small PNGs) stay in storage (section 5.3).
