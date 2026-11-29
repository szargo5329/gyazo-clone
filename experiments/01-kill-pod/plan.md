# Experiment 1: kill pod (M3)

Status: **run 2026-11-29; results in [results.md](results.md).** Method decision: D-035. The
hypotheses below are unchanged since the run; surprises are recorded in the results.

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
