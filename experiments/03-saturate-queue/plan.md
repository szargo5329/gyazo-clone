# Experiment 3: saturate the queue (M4)

Status: **planned; not run.** Acceptance criteria: `docs/m4-plan.md` A1 (the worker scales on
queue length) and A6 (a stuck-job alert). Method decision: D-035 (load Jobs in the cluster),
D-039 (KEDA add-on).

Two variants, run separately, in this order:
- **3a-1: real backlog.** Pause the worker with KEDA, put 16 real upload jobs on the queue
  through the public gateway, unpause, and watch KEDA and its HPA (A1 as written).
- **3b: one poison message.** Send one well-formed job for an image that doesn't exist,
  watch it retry until it is given up, and watch `WorkerStuckJob` fire and resolve (A6).

A synthetic-backlog variant (many jobs for non-existent images) was considered and is **not
run** (owner decision, section 1 "3a-2").

(AWS equivalent: an SQS queue driving a KEDA `aws-sqs-queue` scaler on EKS, or an ECS
service with target tracking on `ApproximateNumberOfMessagesVisible`; the poison message is
the SQS `maxReceiveCount` path, with the drop here standing in for a dead-letter queue.)

## 1. Hypotheses

All numbers come from the code and config at main `12d7fb6`, plus live read-only reads on
2026-12-10 where marked "measured". Each item is checked separately in `results.md`.

### Facts the predictions rest on
KEDA (`deploy/manifests/keda/keda.yaml`, managed add-on, operator image `keda:2.19.0`, measured):
- `pollingInterval: 30` (`:40`), `cooldownPeriod: 300` (`:44`), `minReplicaCount: 1` (`:46`),
  `maxReplicaCount: 3` (`:49`), `queueLength: "5"` (`:57`).
- `cooldownPeriod` only applies to the step to 0 replicas ("the KEDA `cooldownPeriod` only
  applies when scaling to 0", ScaledObject spec, KEDA 2.19 docs). With `minReplicaCount: 1`
  it never applies here; the comment at `keda.yaml:41-43` says the same.
- The azure-queue scaler's `queueLengthStrategy` defaults to **`all`**: "considers both
  visible and invisible messages" (Azure Storage Queue scaler, KEDA 2.19 docs). So a job
  that a worker has received but not deleted still counts. (The comment in
  `infra/terraform/modules/identity/main.tf:115-119` assumes peek first; per the docs, peek is
  only the `visibleonly` strategy. Same role either way.)
- Desired replicas = ceil(queue length / 5), capped at 3. 16 messages → ceil(3.2) = 4 → **3**.
- KEDA creates HPA `keda-hpa-worker` with **no `behavior`** (measured: the live HPA spec has
  none), so the Kubernetes defaults apply: scale-up stabilization 0 s, at most +100 % or +4
  pods per 15 s (so 1 → 3 in one step); scale-down stabilization **300 s**, then down to the
  recommendation at once (100 % per 15 s). The HPA controller syncs every 15 s
  (kube-controller-manager default; AKS-managed, not verified here).
- Pause: `autoscaling.keda.sh/paused-replicas: "0"` "will scale your current workload to
  specified amount of replicas and pause autoscaling"; to unpause, "remove all paused
  annotations from the `ScaledObject`" (Scaling Deployments, KEDA 2.19 docs). The docs don't
  say whether KEDA keeps or deletes the HPA while paused; the run records it.
- Scaling from 0: when the target has 0 replicas and the trigger is active, KEDA itself (not
  the HPA) scales to `minReplicaCount` (1); the HPA takes over from 1 replica. (From KEDA's
  scale executor source, not re-verified for 2.19.)

Worker (`app/worker/gyazo_worker/worker.py`, `deploy/manifests/worker.yaml`):
- Receives up to 8 messages per call (`worker.py:394`), polls every 2 s when idle (`:383`).
- Visibility timeout **60 s**: `JOB_VISIBILITY_TIMEOUT` is not set in `worker.yaml:69-81`, so
  the default applies (`worker.py:278`, `:389`).
- `MAX_ATTEMPTS = 5` (`:39`). A failed attempt with `dequeue_count < 5` is left for retry
  (`:154-155`, result `error`). At `dequeue_count >= 5` the job is given up (`:141-150`): it
  tries to mark the record failed; if the record doesn't exist, `ResourceNotFoundError` →
  the job is deleted, result `poison`.
- `worker_max_dequeue_count` holds the highest dequeue count of a poll for 60 + 30 = **90 s**
  (`PeakHold`, `:354-376`, `:390`).
- Requests 50m CPU, 256Mi memory per pod (`worker.yaml:89-91`).
- Job time, measured in experiment 1 (`experiments/01-kill-pod/results.md` line 158): a fresh
  pod processed its first job about 3.6 s after it was created, then 6000×6000 jobs at about
  0.3–0.4 s each. Small (64 px) jobs take about 0.15 s.

Alert (`observability/rules/slo.yml:115-126`, group `prg-gyazo-dev-worker`):
`sum(increase(worker_jobs_total{result="poison"}[10m])) > 0 or max(worker_max_dequeue_count) > 3`,
no `for`, severity 2, evaluated every minute (`infra/terraform/modules/monitoring/alerts.tf:31`),
auto-resolves after the condition is false for 10 min (`alerts.tf:52-56`). Worker scrape
interval 30 s (`deploy/manifests/monitoring/podmonitors.yaml:50`).

Capacity (measured 2026-12-10, `kubectl describe node`): one Standard_D4s_v6 node, 2212m of
3860m CPU requested, so 1648m free. The worst case adds 2 workers (2 × 50m) and 2 load pods
(2 × 25m) = 150m. Memory: 2 × 256Mi more, against about 12 GiB allocatable. Fits; the cluster
autoscaler shouldn't add a node.

### 3a-1: a real backlog of 16 uploads

Setup: pause at 0 replicas, run two `load-burst` Jobs 65 s apart (each: seed + 7 uploads of
6000×6000 PNGs, `deploy/manifests/experiments/cronjob.yaml:160-171`), so 16 jobs wait. The
65 s gap keeps every rolling 60 s window at 8 uploads (client cap 8/min, gateway 10/min).
Then unpause.

**Design problem: a race, so the prediction is "no scale-out".** The backlog is tiny. After
unpause, KEDA scales 0 → 1; that pod starts in about 3.6 s and drains 16 large jobs in about
5–6 s more (8 per receive). The HPA only adds pods when one of its 15 s syncs reads ≥ 6
messages (ceil(6/5) = 2), i.e. within about 7 s of KEDA's scale-up. If the HPA was kept
during the pause, that is roughly a coin toss; if KEDA recreates it on unpause, a new HPA's
first sync is about 15 s after creation (the controller's fixed resync delay, design-verified
from Kubernetes source only), after the queue is empty. And in normal operation (uploads
capped at 8/min, about 0.15 s per job) the queue never holds more than one or two messages,
so KEDA never scales above 1 on real traffic. That is correct behaviour, not a fault; it
means A1's "replicas > 1" can only be shown with an artificial backlog, which the owner chose
not to run. 3a-1 runs anyway: it is A1 as written (uploads through the public gateway), it
tests pause/unpause and no data loss, and it records the scaling machinery that **is**
observable with real uploads: what KEDA's metric and the HPA read during and right after the
unpause, and what they decided (H3a.7).

| ID | Prediction | Refuted if |
|---|---|---|
| H3a.1 | **Pause works:** within 30 s of the annotation, the ScaledObject shows `PAUSED=True` and the worker Deployment has 0 replicas; the worker pod gets SIGTERM and exits cleanly (`shutdown requested` in its log, no restart). | Replicas stay at 1 for more than 30 s, or the pod is killed mid-job |
| H3a.2 | **16 jobs wait:** both `load-burst` Jobs report 8 uploads with 201 (seed + 7 each); no worker pod exists until the unpause. | Fewer than 16 201s (then the run uses the number that got 201), or a worker pod appears while paused |
| H3a.3 | **KEDA resumes from 0:** within 30 s of removing the annotation (one polling interval; expected a few seconds, since the annotation change triggers a reconcile), the Deployment goes 0 → 1. | Still 0 replicas 30 s after the unpause |
| H3a.4 | **Prediction: no scale-out.** The Deployment's replica count never exceeds 1 (`kube_horizontalpodautoscaler_status_desired_replicas` stays 1; no `SuccessfulRescale` event above 1). Confidence is low (the race above): **if replicas reach 2 or 3, H3a.4 is refuted and A1 is shown by 3a-1**, which is the better outcome; record the HPA reading (`TARGETS`) that caused it. | Replicas reach 2 or more |
| H3a.5 | **No data loss:** all 16 images reach `ready` (both `load.py` "data check: PASS"), within 60 s of the unpause; worker logs show 16 `processed id=` lines, 16 unique IDs; `worker_jobs_total` non-ok results stay 0. | Any image not ready, a duplicate, any non-ok result |
| H3a.6 | **If it scaled (H3a.4 refuted), it scales back:** replicas return to 1 within 300 s (HPA scale-down stabilization) + 30 s after the queue empties; the extra pods terminate cleanly (`Killing` events, `shutdown requested`). | Replicas > 1 more than 6 min after the queue emptied |
| H3a.7 | **The machinery reads the queue, and its decision follows the formula.** (a) While paused with 16 jobs waiting, KEDA's external metric `s0-azure-queue-image-jobs` reads **16** (± the approximate count), if KEDA serves it while paused (untested; a failed read is recorded, not a refutation). (b) In the HPA status polled every 5 s from T_unpause to T_unpause + 2 min, every sample satisfies `desiredReplicas = min(3, max(1, ceil(currentReplicas × averageValue / 5)))`, equivalently `ceil(KEDA's raw total / 5)` (target type `AverageValue` 5: the HPA's `averageValue` is the total divided by the current replicas, so it must be multiplied back). (c) Prediction from the race: the first HPA sample after the Deployment reaches 1 replica shows a value **≤ 5** (queue already drained or nearly), so `desiredReplicas` stays 1; `kube_horizontalpodautoscaler_status_desired_replicas` stays 1 over the window. | (a) a served reading far from the number of 201 uploads; (b) any sample where desiredReplicas doesn't match the formula (beyond the HPA's 10 % tolerance); (c) a first sample with a value ≥ 6 (then H3a.4 should be refuted too, and the race model is wrong) |

### 3b: one poison message (A6)

Setup: from inside the api pod, with the api's own identity (Storage Queue Data Message
Sender, `infra/terraform/modules/identity/main.tf:62-65`) and its own code path, publish one
job for the fixed fake ID `AAAAAAAAAAAAAAAAAAAAAA` (22 × "A": valid shape for
`worker.py:201`, `job_id` `:217-219`; not a real image, the chance of a collision is 62⁻²²).
`AzureStore.enqueue` (`app/api/gyazo_api/storage.py:148-159`) sends `job_message()`
(`:40-52`): `{"id": "AAAA…"}` (no `trace` key outside a recording span, which the worker
accepts, `:227-240`), base64-encoded by `TextBase64EncodePolicy` (`:104-109`), which
`decode_message` (`worker.py:204-214`) decodes. No new role, no new code.

Timeline (T0 = the send; each receive r_k comes up to 2 s after the message becomes
visible, so r_k ≈ T0 + 60·(k−1) + up to 2·k s):

| Attempt | Time | Worker result | `worker_max_dequeue_count` |
|---|---|---|---|
| 1 | r1 ≈ T0 + 0–2 s | `download_blob` → `ResourceNotFoundError` → retry, `error` (`worker.py:122`, `:154-155`) | 1 |
| 2 | ≈ T0 + 60–64 s | same | 2 |
| 3 | ≈ T0 + 120–126 s | same | 3 |
| 4 | r4 ≈ T0 + 180–188 s | same | **4: the alert condition (> 3) becomes true** |
| 5 | r5 ≈ T0 + 240–250 s | same, then `dequeue_count >= 5` → `_give_up` → `update_entity` (merge) on a missing record → `ResourceNotFoundError` → delete, `poison` (`:141-150`) | 5, held until r5 + 90 s ≈ T0 + 5.6 min, then 0 |

Alert: fires at the first rule evaluation after a scrape that saw the gauge at 4: r4 + up to
30 s (scrape) + up to 60 s (evaluation) ≈ **T0 + 3.0–4.6 min**, plus Azure Monitor's ingestion
delay (not documented; 2.5 min allowed). It stays true through the poison branch: the poison
increment (scraped by r5 + 30 s) stays in the 10-minute window until about r5 + 10.5 min ≈
T0 + 15 min. Then 10 min of `time_to_resolve`: **Resolved ≈ T0 + 25 min**.

| ID | Prediction | Refuted if |
|---|---|---|
| H3b.1 | **Injection uses only the api's identity and code:** the `kubectl exec` exits 0 and prints `sent`; no role assignment or new code is needed. | The send fails (e.g. 403), or needs anything beyond the exec |
| H3b.2 | **Five attempts, then dropped:** the worker log shows 4 `transient failure id=… attempt=1..4` lines about 60 s apart, then `giving up id=… after 5 attempts` and `record id=… no longer exists; dropping job`. **The worker-log counts are authoritative.** Cross-check: `sum by (result) (increase(worker_jobs_total{result=~"error\|poison"}[30m]))` over the run reads `error` ≈ 4 and `poison` ≈ 1, each ±1 (`increase()` extrapolates at the window edges). | Log counts other than 4 transient failures + 1 give-up/drop, a 6th attempt, the worker crashing/restarting, or PromQL off by more than 1 |
| H3b.3 | **The gauge leads the poison:** `max(worker_max_dequeue_count)` reads 4 at T0 + 3.0–3.7 min, 5 at T0 + 4.0–4.7 min, and 0 again by T0 + 6.5 min. | Gauge never reaches 4 (the A6 dequeue branch can't fire), or stays > 0 past T0 + 7 min |
| H3b.4 | **`WorkerStuckJob` is Fired within 7 min of T0** (expected 3–5 min), and the action group is notified (email only if a receiver exists). | Not Fired within 7 min |
| H3b.5 | **It resolves:** Resolved between T0 + 20 and T0 + 28 min. | Still Fired at T0 + 28 min, or Resolved before T0 + 15 min (that would mean the poison branch didn't hold) |
| H3b.6 | **No side effects:** KEDA stays at 1 replica (queue length 1 → ceil(1/5) = 1); no table row is created for the fake ID (merge on a missing entity fails, it doesn't insert); the queue is empty afterwards. | Replicas > 1, a record appears (`GET /api/images/AAAA…` returns 200), or the message is still there after T0 + 6 min |

### 3a-2: synthetic backlog — not run

**Not run (owner decision 2026-12-10 UTC): real uploads only.** The variant would have sent
15 jobs for non-existent images, which stay on the queue (and in KEDA's `all` count) for
about 4 minutes until the poison path drops them: a backlog the HPA can't miss. Without it,
A1's "replicas > 1" is expected to stay **unproven**, unless 3a-1 refutes H3a.4. If it stays
unproven, it goes in the M4 known-gaps table (`docs/spec.md` "Milestone status") with the
reasoning from 3a-1: at the 8/min upload cap and about 0.15–0.4 s per job, one worker drains
any real backlog within seconds, faster than the HPA's 15 s sync. Close-by trigger: a load
test that can exceed one worker's throughput, or a heavier processor (M-AI), whichever comes
first. What 3a-1 does prove is recorded under H3a.7.

## 2. Steady state and how it is measured

Steady state: worker 1 replica, HPA desired 1, queue depth 0, `worker_jobs_total` only `ok`,
`WorkerStuckJob` not firing.

### Primary evidence
- **3a-1:** the two `load.py` CSVs (`load-burst`, format as in experiment 1, section 2): upload
  statuses, the data check. Plus a timestamped watch of the Deployment and the HPA (Kubernetes
  is the truth for replica counts at 1 s resolution; Prometheus samples every 30 s):
  ```bash
  ts() { while IFS= read -r l; do printf '%s %s\n' "$(date -u +%H:%M:%S.%3N)" "$l"; done; }
  kubectl -n gyazo get deploy worker -w --no-headers \
    -o custom-columns=SPEC:.spec.replicas,READY:.status.readyReplicas | ts > "$D/$RUN-deploy.log" &
  kubectl -n gyazo get hpa -w --no-headers | ts > "$D/$RUN-hpa.log" &   # TARGETS shows what the HPA read
  kubectl -n gyazo get scaledobject worker -w --no-headers | ts > "$D/$RUN-so.log" &
  ```
- **3a-1, the scaling decision (H3a.7):** the HPA object polled every 5 s from just before
  T_unpause until 2 min after it (status `currentMetrics`, `desiredReplicas`,
  `currentReplicas`, `conditions`), plus KEDA's external metric while paused and during the
  same window. Commands in 5.1. Only replica counts and metric values: no image IDs.
- **3b:** the worker logs (counts and times only; the fake ID isn't a capability link,
  but logs from 3a-1 hold real IDs, so all worker logs stay in `$SCRATCH`), and the Fired /
  Resolved times from Azure Monitor (alerts query as in experiment 2, section 2, filtered on
  `prg-gyazo-dev-worker`).

### Secondary evidence: managed Prometheus (30 s step, scripted in 5.4)
```promql
# Replicas (kube-state-metrics; kube_deployment_status_replicas is NOT collected, checked
# 2026-12-10, so the dashboard panel planned in docs/m4-plan.md item 4 must use these)
max(kube_horizontalpodautoscaler_status_desired_replicas{namespace="gyazo",horizontalpodautoscaler="keda-hpa-worker"})
max(kube_horizontalpodautoscaler_status_current_replicas{namespace="gyazo",horizontalpodautoscaler="keda-hpa-worker"})
max(kube_deployment_spec_replicas{namespace="gyazo",deployment="worker"})
max(kube_deployment_status_replicas_available{namespace="gyazo",deployment="worker"})
# Queue depth as the worker sees it (absent while the worker is at 0)
max(worker_queue_depth)
# A6 signals
max(worker_max_dequeue_count)
sum(increase(worker_jobs_total{result="poison"}[10m]))
# The alert expression itself (true = a series is returned)
sum(increase(worker_jobs_total{result="poison"}[10m])) > 0 or max(worker_max_dequeue_count) > 3
# Results over the variant (set the range to its length)
sum by (result) (increase(worker_jobs_total[30m]))
# Worker pods and restarts
count(up{namespace="gyazo",pod=~"worker-.*"})
max(kube_pod_container_status_restarts_total{namespace="gyazo",container="worker"})
```
Counter resets: each new worker pod starts its counters at 0 under a new `pod` label;
`increase()` and `sum` handle that, as in experiment 1.

### Tertiary evidence: Kubernetes
Events on the ScaledObject and the HPA (`SuccessfulRescale`, KEDA's own events), `Killing`
events for every worker pod that stops, and the condition times of every worker pod
(`PodScheduled`, `Initialized`, `ContainersReady`, `Ready`) (README rules P6). Deleted pods
lose their conditions at once, so they are snapshotted every ~15 s from just before the pause
to T_unpause + 6 min (`pod_poll`, 5.1); for 3b one snapshot before T0 and one after suffice
(no pod is created or deleted).

## 3. Blind spots

- **Queue depth while the worker is at 0.** `worker_queue_depth` comes from the worker, so it
  is absent while paused. The orchestrator's identity has no queue data role (Owner has no
  data actions; shared-key access is disabled), so `az storage message peek` is not an option,
  and adding a role is out of scope. Instead: the count of 201 uploads in the two CSVs
  (primary), and KEDA's own reading (read-only, untested while paused):
  `kubectl get --raw "/apis/external.metrics.k8s.io/v1beta1/namespaces/gyazo/s0-azure-queue-image-jobs?labelSelector=scaledobject.keda.sh%2Fname%3Dworker"`.
- **The race in 3a-1** is decided within seconds; Prometheus (30 s scrape) can't see it. The
  `-w` logs above (1 s resolution, API server times) are the evidence.
- **KEDA's approximate count.** `all` reads Get Queue Metadata's approximate message count,
  which Azure documents as approximate. With 1–16 messages it should be exact enough; not
  verified.
- **`ready_after_s` is still measured at the end of the run** (experiment 1 follow-up 7,
  trigger "before experiment 3", not done). Processing times come from the worker logs
  instead. Re-target the follow-up in the results.
- **A hung worker is not covered by A6** (`slo.yml:113-114`): it stops reporting, and the
  alert needs the worker's own metrics.
- **Alert delivery** depends on an email receiver on `ag-gyazo-dev` (untested without one).

## 4. Preconditions and pre-flight checks

### 4.1 Before asking for the run
1. This plan reviewed (fresh `reviewer` subagent) and merged; auditor sign-off.
2. **Cluster Running:** the nightly schedule stops it. Start it with `aks-power` (D-038 class 2,
   pre-approved), confirm `az aks show -g rg-gyazo-dev -n aks-gyazo-dev --query powerState.code
   -o tsv` prints `Running`, and wait until the api, worker, KEDA operator and `ama-metrics`
   pods are Ready.
3. Load templates installed (`kubectl apply -k deploy/manifests/experiments`, experiment 2 step
   5.0; the same approval). `load-burst` is unchanged since experiment 1.
4. Experiment 2 finished, its alerts Resolved and the api's blob role restored (3a-1 needs
   uploads to work; a firing edge alert would muddle notifications).
5. `$SCRATCH` = the orchestrator session's scratchpad (outside the repo). Worker logs go only
   there.

### 4.2 Read-only checks before each variant (output goes in `results.md`)
```bash
kubectl -n gyazo get deploy,pods -o wide                       # api 1/1, worker 1/1
kubectl -n gyazo get scaledobject worker                       # READY=True, ACTIVE=False, PAUSED=False
kubectl -n gyazo get hpa keda-hpa-worker                       # REPLICAS 1, TARGETS 0/5 (avg)
kubectl -n gyazo get hpa keda-hpa-worker -o jsonpath='{.spec.behavior}'   # empty (defaults, section 1)
kubectl -n gyazo get scaledobject worker -o jsonpath='{.metadata.annotations}'  # no autoscaling.keda.sh/*
kubectl get pods -A --field-selector=status.phase=Pending      # none
kubectl describe node | grep -A8 "Allocated resources"         # allocatable CPU minus requests >= 150m
                                                               # (2 workers + 2 load pods), else stop
kubectl -n kube-system get deploy keda-operator \
  -o jsonpath='{.spec.template.spec.containers[0].image}'       # record the KEDA version
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker \
  -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}'   # baseline restarts
az monitor action-group show -g rg-gyazo-dev -n ag-gyazo-dev --query "length(emailReceivers)"   # count only
```
Prometheus: `max(worker_queue_depth)` = 0, `max(worker_max_dequeue_count)` = 0, the
`WorkerStuckJob` expression returns nothing, and the alerts query shows no Fired
`WorkerStuckJob`.

For 3b also check that the fake ID doesn't exist (public, no key; a 404 is a 4xx and
doesn't touch the SLO):
```bash
curl -s -o /dev/null -w '%{http_code}\n' "https://gyazo-dev-px0x8.centralus.cloudapp.azure.com/api/images/AAAAAAAAAAAAAAAAAAAAAA"   # 404
```

**Time budget:** nightly `aks-power` stop at 06:17 UTC (D-025). 3a-1 takes about 15 min, 3b
about 30 min (until Resolved). **Do not start a variant with less than 60
minutes left before 06:17 UTC.** A cut-off variant is discarded and re-run another day.

## 5. Method

Steps that change cluster or queue state are marked **(approved)**, with the approval in
section 7, or **(ask)**. Waits use the Monitor tool, never a foreground `sleep`.

### 5.1 Variant 3a-1: real backlog
```bash
RUN=3a1-$(date -u +%Y%m%dT%H%M%SZ); D=experiments/03-saturate-queue/data; mkdir -p "$D"
date -u +%s > "$SCRATCH/$RUN.start"
# start the three -w watches from section 2 now (deploy, hpa, scaledobject)
OLD=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o name | head -1)
kubectl -n gyazo logs -f --timestamps "$OLD" > "$SCRATCH/$RUN-worker-old.log" &

# Pod condition times (README rule P6). A deleted pod's conditions are gone the moment it
# is deleted; only its Killing event survives (about 1 h). So snapshot every worker pod's
# conditions now and every ~15 s until T_unpause + 6 min (the old pod is deleted at the
# pause; any scaled-in pod later). Read-only; run by the Monitor tool, stopped at
# T_unpause + 6 min. A narrow jsonpath, not the full pod JSON: names, phase, condition
# times and restarts only, so no env values or anything else ends up in data/.
pod_poll() {
  while :; do
    printf '# %s\n' "$(date -u +%H:%M:%S.%3N)"
    kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o jsonpath=\
'{range .items[*]}{.metadata.name} phase={.status.phase} created={.metadata.creationTimestamp} deleting={.metadata.deletionTimestamp} {range .status.conditions[*]}{.type}={.lastTransitionTime} {end}restarts={.status.containerStatuses[0].restartCount}{"\n"}{end}' 2>&1
    sleep 15   # inside the Monitor-run loop, not a foreground sleep
  done
}
pod_poll > "$D/$RUN-worker-pods.log" &

date -u +%Y-%m-%dT%H:%M:%S.%3NZ                    # T_pause
kubectl -n gyazo annotate scaledobject worker autoscaling.keda.sh/paused-replicas="0"   # (approved)
kubectl -n gyazo wait --for=delete pod -l app.kubernetes.io/name=gyazo-worker --timeout=120s
kubectl -n gyazo get scaledobject worker           # PAUSED=True (H3a.1)
kubectl -n gyazo get hpa                           # does the HPA still exist while paused? record

J1=load-burst-$(date -u +%s)
kubectl -n gyazo create job "$J1" --from=cronjob/load-burst                          # (approved)
kubectl -n gyazo logs -f "job/$J1" > "$D/$RUN-burst1.csv" &
# Wait (Monitor) until burst1.csv has the seed row and 7 upload rows (the LAST of the 8), all 201.
# Then wait (Monitor) until 65 s after the first of those 8 rows' ts.
J2=load-burst-$(date -u +%s)
kubectl -n gyazo create job "$J2" --from=cronjob/load-burst                          # (approved)
kubectl -n gyazo logs -f "job/$J2" > "$D/$RUN-burst2.csv" &
# Wait (Monitor) until burst2.csv has its 8th upload row, all 201: the queue now holds 16 jobs.
XM="/apis/external.metrics.k8s.io/v1beta1/namespaces/gyazo/s0-azure-queue-image-jobs?labelSelector=scaledobject.keda.sh%2Fname%3Dworker"
kubectl get --raw "$XM" > "$D/$RUN-keda-metric-paused.json" 2>&1 || true   # H3a.7(a); may fail while paused (untested)

# H3a.7(b, c): poll the scaling decision every ~5 s, from now until T_unpause + 2 min.
# Read-only; the Monitor tool runs this loop and stops it after 2 min past T_unpause.
# One line per sample: time, HPA desired/current replicas, the metric value the HPA read,
# then KEDA's own reading (or the error), so both can be compared with the formula.
hpa_poll() {
  while :; do
    t=$(date -u +%H:%M:%S.%3N)
    h=$(kubectl -n gyazo get hpa keda-hpa-worker -o jsonpath=\
'{.status.desiredReplicas} {.status.currentReplicas} {.status.currentMetrics[0].external.current.averageValue} {.status.lastScaleTime}' 2>&1)
    m=$(kubectl get --raw "$XM" 2>&1 | jq -r '[.items[]?.value] | join(",")' 2>/dev/null || echo err)
    printf '%s desired,current,avgValue,lastScale=%s keda=%s\n' "$t" "$h" "$m"
    sleep 5   # inside the Monitor-run loop, not a foreground sleep
  done
}
hpa_poll > "$D/$RUN-hpa-poll.log" &                # start ~10 s before the unpause
kubectl -n gyazo get hpa keda-hpa-worker -o yaml > "$D/$RUN-hpa-before-unpause.yaml" 2>&1 || true

date -u +%Y-%m-%dT%H:%M:%S.%3NZ                    # T_unpause
kubectl -n gyazo annotate scaledobject worker autoscaling.keda.sh/paused-replicas-     # (approved)
# Full HPA objects at T_unpause + 15, 30, 60 s (status.currentMetrics, conditions such as
# AbleToScale / ScalingActive / ScalingLimited, with their messages):
#   kubectl -n gyazo get hpa keda-hpa-worker -o yaml > "$D/$RUN-hpa-u+<N>s.yaml"
# Stop hpa_poll at T_unpause + 2 min and pod_poll at T_unpause + 6 min (kill the background jobs).
# Wait (Monitor) on $D/$RUN-deploy.log: first SPEC=1 line (H3a.3); note the max SPEC seen (H3a.4).
NEW=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o name)
for p in $NEW; do kubectl -n gyazo logs -f --timestamps "$p" > "$SCRATCH/$RUN-$(basename "$p").log" & done
# Wait (Monitor) until the worker logs together have 16 "processed id=" lines, or 5 min (abort).
# Then wait 6 min (Monitor) on the deploy log for SPEC back at 1 if it ever went above 1 (H3a.6).
kubectl -n gyazo wait --for=condition=Complete "job/$J1" "job/$J2" --timeout=900s
```
Both bursts finish their 300 s of GETs and the verify phase (`--verify-timeout=240`) on their
own; the unpause comes at about 75 s, well before J1's verify starts (about 306 s).

### 5.2 Variant 3b: poison message
Start only when the worker is back at 1 replica, HPA desired is 1, and 4.2 passes again.
```bash
RUN=3b-$(date -u +%Y%m%dT%H%M%SZ); date -u +%s > "$SCRATCH/$RUN.start"
W=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o name | head -1)
kubectl -n gyazo logs -f --timestamps "$W" > "$SCRATCH/$RUN-worker.log" &
date -u +%Y-%m-%dT%H:%M:%S.%3NZ | tee "$SCRATCH/$RUN.t0"                      # T0
kubectl -n gyazo exec deploy/api -c api -- python -c '
from gyazo_api.config import Settings
from gyazo_api.storage import AzureStore
AzureStore(Settings.from_env()).enqueue("A" * 22)
print("sent")
'                                                                              # (approved)
```
Why this works without new access: the exec runs in the api container with its environment
(the workload-identity variables the webhook injected, `OWNER_API_KEY_FILE`,
`PUBLIC_BASE_URL`), so `Settings.from_env()` and `DefaultAzureCredential` behave as in the
api itself (`app/api/gyazo_api/config.py:58-93`, `storage.py:89-115`). `python` is the image's
venv (`PATH=/app/.venv/bin`, `app/api/Dockerfile`). Tracing isn't configured in this process,
so no `trace` key is added. Nothing is printed except `sent`.

Then, read-only, with Monitor until-loops:
- the worker log: each `transient failure … attempt=N` line (N = 1..4), then the give-up and
  drop lines (H3b.2); stop waiting at T0 + 8 min (abort);
- Prometheus every minute: `max(worker_max_dequeue_count)` (H3b.3);
- the alerts query every minute until `WorkerStuckJob` is Fired (H3b.4), then every 2 min
  until Resolved, or T0 + 30 min (H3b.5);
- `kubectl -n gyazo get hpa keda-hpa-worker` once at T0 + 1 min and T0 + 3 min (H3b.6);
- after T0 + 6 min, `curl …/api/images/AAAAAAAAAAAAAAAAAAAAAA` → 404 (H3b.6).

### 5.3 Clean up
```bash
kubectl -n gyazo get scaledobject worker -o jsonpath='{.metadata.annotations}'   # no paused annotation
kubectl diff -k deploy/manifests/keda               # empty: no drift
kubectl -n gyazo get deploy worker                  # 1/1
```
The load templates are removed after both experiments (`kubectl delete -k
deploy/manifests/experiments`, ask). The 16 test images (synthetic solid colours) stay in
storage like every other image (retention is an M4 known gap). No data is deleted: the fake
job is removed by the worker's own poison handling, not by us.

### 5.4 Scripted evidence capture
Saved as `$SCRATCH/capture-03.sh` and run after each variant with its run name (and after
the alert Resolved for 3b). Same `promq` helper as experiment 2 (section 5.5 there),
writing to `experiments/03-saturate-queue/data/<RUN>/`:
```bash
#!/usr/bin/env bash
# capture-03.sh <RUN>: PromQL over [start - 10 min, now], events, pod conditions, alerts. Read-only.
set -euo pipefail
RUN=$1; D=experiments/03-saturate-queue/data/$RUN; mkdir -p "$D"
START=$(( $(cat "$SCRATCH/$RUN.start") - 600 )); END=$(date -u +%s)
EP=$(MSYS_NO_PATHCONV=1 az resource show -g rg-gyazo-dev -n amw-gyazo-dev \
  --resource-type Microsoft.Monitor/accounts --query properties.metrics.prometheusQueryEndpoint -o tsv)
promq() {
  MSYS_NO_PATHCONV=1 az rest --method post --url "$EP/api/v1/query_range" \
    --resource https://prometheus.monitor.azure.com \
    --headers Content-Type=application/x-www-form-urlencoded \
    --body "query=$(jq -rn --arg q "$2" '$q|@uri')&start=$START&end=$END&step=30s" > "$D/promql-$1.json"
}
H='namespace="gyazo",horizontalpodautoscaler="keda-hpa-worker"'
promq hpa-desired "max(kube_horizontalpodautoscaler_status_desired_replicas{$H})"
promq hpa-current "max(kube_horizontalpodautoscaler_status_current_replicas{$H})"
promq deploy-spec 'max(kube_deployment_spec_replicas{namespace="gyazo",deployment="worker"})'
promq deploy-available 'max(kube_deployment_status_replicas_available{namespace="gyazo",deployment="worker"})'
promq queue-depth 'max(worker_queue_depth)'
promq max-dequeue 'max(worker_max_dequeue_count)'
promq poison-10m 'sum(increase(worker_jobs_total{result="poison"}[10m]))'
promq stuck-expr 'sum(increase(worker_jobs_total{result="poison"}[10m])) > 0 or max(worker_max_dequeue_count) > 3'
promq results-5m 'sum by (result) (increase(worker_jobs_total[5m]))'
promq worker-up 'count(up{namespace="gyazo",pod=~"worker-.*"})'
promq worker-restarts 'max(kube_pod_container_status_restarts_total{namespace="gyazo",container="worker"})'
kubectl -n gyazo get events --sort-by=.lastTimestamp -o wide > "$D/events-gyazo.txt"   # incl. Killing, SuccessfulRescale
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-worker -o jsonpath=\
'{range .items[*]}{.metadata.name} created={.metadata.creationTimestamp} {range .status.conditions[*]}{.type}={.lastTransitionTime} {end}restarts={.status.containerStatuses[0].restartCount}{"\n"}{end}' \
  > "$D/worker-pod-conditions.txt"
kubectl -n gyazo describe scaledobject worker > "$D/scaledobject.txt"
kubectl -n gyazo describe hpa keda-hpa-worker > "$D/hpa.txt"
SUB=$(az account show --query id -o tsv)
MSYS_NO_PATHCONV=1 az rest --method get --url \
  "https://management.azure.com/subscriptions/$SUB/providers/Microsoft.AlertsManagement/alerts?api-version=2023-07-12-preview&timeRange=1d" \
  > "$SCRATCH/$RUN-alerts.json"
jq -r '.value[] | select((.properties.essentials.alertRule // "") | test("prg-gyazo-dev-worker")) |
  [.name, .properties.essentials.monitorCondition, .properties.essentials.startDateTime,
   (.properties.essentials.monitorConditionResolvedDateTime // "")] | @tsv' \
  "$SCRATCH/$RUN-alerts.json" > "$D/alerts.tsv"
```
A deleted pod's conditions are gone **immediately** (the pod object is removed); only its
`Killing` event survives, for about 1 h. So the condition times of the old worker pod
(deleted at the pause) and of any scaled-in pod come from the `pod_poll` snapshots in 5.1
(`data/<RUN>-worker-pods.log`), not from this script; this script only adds the pods still
alive and the events, and must run within the hour.
Also: worker-log counts (lines per pattern and their times relative to T_unpause or T0,
never the IDs), the `load.py` summary lines, and a dashboard screenshot of the Worker row
(Queue depth, Jobs per second by result). The replica, dequeue and edge panels aren't in the
dashboard yet (`docs/m4-plan.md` item 4); the PromQL above stands in for them.

## 6. Abort criteria and rollback

Rollback is always "back to the manifests": no paused annotation, worker 1..3 under KEDA,
`kubectl diff -k deploy/manifests/keda` empty.
- **Worker not at 0 within 60 s of the pause, or any worker pod killed mid-job:** remove the
  annotation (approved), record H3a.1 refuted.
- **Worker not back to ≥ 1 within 2 min of the unpause:** check `kubectl describe scaledobject
  worker` and the keda-operator logs (read-only). Re-run the annotation removal. If KEDA still
  doesn't scale: `kubectl -n gyazo scale deployment/worker --replicas=1` **(ask)**; KEDA may
  fight a manual scale, so tell the owner. The queue is durable (7-day message TTL by
  default): jobs wait, nothing is lost.
- **An image not ready 5 min after the unpause:** worker logs, `worker_jobs_total`; record
  H3a.5 refuted.
- **A pod Pending with `Insufficient cpu`:** stop sending, record; the autoscaler may add a
  node (about $0.114/h until it scales down, D-033): tell the owner.
- **Any 429** in the CSVs: the burst timing is wrong; stop.
- **3b: no give-up by T0 + 8 min, or a 6th attempt:** the poison path isn't working. If the
  give-up keeps failing with another error, the message retries every 60 s and keeps the
  alert firing. Removing it would be a queue-message delete (data deletion): **ask** before
  any such step (for example from the worker pod, whose identity can delete messages).
- **Worker restarts or crashes in any variant:** stop, collect logs, record.

## 7. Blast radius, safety, cost and approvals

- **Dev only** (`rg-gyazo-dev`, namespace `gyazo`). While paused, new uploads wait instead of
  being processed (for about 75 s); no user is affected.
- **No IAM changes, no Terraform, no Azure resource changes.** The injection uses the api's
  existing Queue Message Sender role from inside its own pod.
- **No data deletion.** The fake jobs are dropped by the worker's poison path; no table row
  is written for them. Test uploads stay in storage.
- **The key stays in the cluster** (CSI mount in the load pods). The exec prints nothing but
  `sent`.
- **Cost:** about 1 h of the already-running cluster; two extra worker pods for a few minutes
  inside the existing node (no new node expected: 150m needed, 1648m free); a few MB of blob
  storage; a handful of queue transactions (fractions of a cent). The worker rule group exists
  already (no new rule cost).

### Approvals
The owner approved, in this session on **2026-12-10 UTC** ("Yes, run all three": experiment 2
blob-role removal, the poison message, the load burst), for this experiment:
- installing the load templates (`kubectl apply -k deploy/manifests/experiments`);
- the load Jobs (`load-burst` × 2 in 3a-1) and deleting them on abort;
- the ScaledObject pause and unpause annotations (`autoscaling.keda.sh/paused-replicas`
  set to "0", then removed);
- the poison-message exec in 3b: **one** message for the fake ID `AAAAAAAAAAAAAAAAAAAAAA`, sent
  from the api pod with the api's identity;
- starting the cluster (`aks-power`, D-038 class 2 anyway).

**Not run (owner decision 2026-12-10 UTC):** the synthetic-backlog variant (3a-2, section 1);
no message beyond the single 3b message is sent. **Not covered, ask first:** a manual `kubectl scale` of the worker, deleting any queue message, `kubectl delete -k` of the
templates, and moving the nightly stop.

## 8. What to record

In `results.md` (template in `experiments/README.md`):
- Approvals (quote the owner's words and the time), the commit, the api, worker and smoke image
  digests, the KEDA operator image.
- Pre-flight output (4.2) before each variant, including the capacity line each time.
- 3a-1 timeline: T_pause, worker 0, each burst's first and 8th upload, the KEDA metric reading
  while paused (or why it failed), whether the HPA existed while paused, T_unpause, SPEC 0 → 1,
  the max SPEC and the HPA `TARGETS` reading at that moment, first and last `processed id=`,
  SPEC back to 1, `Killing` events, pod condition times.
- 3a-1 scaling decision (H3a.7): the `hpa-poll.log` samples from T_unpause − 10 s to
  T_unpause + 2 min as a table (time, desiredReplicas, currentReplicas, the metric value the
  HPA read, KEDA's reading), each checked against `min(3, max(1, ceil(currentReplicas × averageValue / 5)))` (or KEDA's raw total / 5); the HPA
  YAML snapshots (conditions and their messages); KEDA's reading while paused; and the
  `kube_horizontalpodautoscaler_status_desired_replicas` series over the run.
- If H3a.4 holds: the A1 known-gaps row for `docs/spec.md` (A1 "replicas > 1" unproven: one
  worker drains a real backlog faster than the HPA's 15 s sync at the 8/min cap; owner
  decision not to run a synthetic backlog; close-by trigger as in section 1 "3a-2").
- 3b timeline: T0, each attempt's time, the give-up and drop, the gauge values,
  Fired and Resolved times, any email.
- Worker-log counts (never IDs) from `$SCRATCH`; the CSVs and capture outputs in `data/`.
  Before committing anything under `data/`: grep for `X-API-Key`, `sig=` and 22-character
  base62 tokens (the fake ID will match; check that only it does), and run gitleaks on the
  staged diff.
- Verdict per hypothesis ID; lessons; follow-ups with owner and trigger, including: experiment 1
  follow-up 7 (re-target), the dashboard replica panel query (`kube_deployment_status_replicas`
  isn't collected), and the KEDA queue-length comment in `identity/main.tf`.
- The `docs/spec.md` "Milestone status" update (A1, A6) and the experiments index.
