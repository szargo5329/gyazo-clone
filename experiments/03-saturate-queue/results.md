# Experiment 3: saturate the queue — results

Status: **run 2026-12-11 (UTC), written up.** Plan: [plan.md](plan.md). Method: D-035.

Every claim is labelled **verified** (command output, data file, run ID), **design-verified**
or **untested**. Data: [`data/`](data/). Worker logs contain image IDs, so they stay outside
the repo. Only counts and times appear here; the 3b poison lines are kept with the fake ID
redacted.

## Summary

**3a-1 (real backlog).**
- The worker was paused at 0, and a burst of real uploads queued up (8 jobs: seed + 7).
- On unpause, KEDA brought the worker from 0 to 1, and the HPA's first reading (8 jobs
  against a target of 5 per pod) took it to **2 replicas**.
- **M4 acceptance A1 (replicas > 1 on queue length) was observed once,** with real uploads
  but a *paused* backlog, not live traffic through the LB. The scale-out depends on timing:
  the HPA's sync landed 3 s after KEDA's 0 → 1. The plan had predicted no scale-out (H3a.4,
  H3a.7 (c)), so that prediction is refuted, which the plan called the better outcome.
- Every job was processed exactly once, all by the first pod. The queue was empty at most
  9 s after that pod became Ready. The second pod arrived after the work was done.
- The HPA scaled back to 1 replica 5 min 4 s later, which matches its default 300 s
  stabilization window.

**The run deviated from plan, by orchestrator error.** A script bug left the worker paused, and so **down, for 10 h 45 min**, far beyond the owner-approved pause of about 75 s. No user uploads were waiting at the unpause. Only one burst was sent (section 1).

**3b (poison message).**
- One fake job was retried 4 times about 60 s apart, then given up and dropped on the 5th
  attempt.
- `WorkerStuckJob` fired at T0 + **4 min 20 s** and resolved at T0 + **24 min 21 s**. Both
  times are inside the predicted windows.
- There were no side effects: 1 replica throughout, and no record was created for the fake
  ID.

## 1. Run log

All steps ran against the dev cluster at commit **main `d5ae757`**: experiment 2's
`7abf135` plus the alert-disable PR #58, which doesn't touch the worker path. The images
were the digest-pinned api `sha256:279907a7…` and worker `sha256:788a5ec9…`, with KEDA
`2.19.0-29` (AKS add-on). The owner's approval was "Yes, run all three" (2026-12-10 UTC),
which covers the 3a-1 pause, bursts and unpause and the 3b injection. On 3a the owner chose
"real uploads only", so the synthetic variant 3a-2 was dropped.

| Step | Time (UTC) | Evidence |
|---|---|---|
| Pre-flight (4.2) before 3a-1 | 03:47 | verified (orchestrator run record): api 1/1, worker 1/1, 0 restarts; ScaledObject READY=True, ACTIVE=False, PAUSED=False; HPA 0/5, `behavior` empty, no `autoscaling.keda.sh/*` annotation; no Pending pods; node CPU requests 2212m of 3860m (1648m free, ≥ 150m needed); `max(worker_queue_depth)` 0, `max(worker_max_dequeue_count)` 0, stuck expression empty |
| **T_pause** (annotation `paused-replicas: "0"`) | 03:48:03.8 | verified (`3a1-…-so.log`: PAUSED=True at 03:48:05; `-deploy.log`: SPEC 0 at 03:48:05) |
| Old worker pod: `shutdown requested`, then gone | 03:48:06.4 / 03:48:08 | verified (worker log line; `wait --for=delete`) |
| HPA while paused | 03:48:05 | verified (`3a1-…-hpa-while-paused.txt`, `-hpa.log`): KEDA **replaced** the HPA. The new one had min = max = 1, 0 replicas, TARGETS `<unknown>`, and age reset to 0 s |
| Burst 1 (`load-burst-1796960890`): seed + 7 uploads, all 201 | 03:48:14 to 03:48:19 | verified ([`3a1-…-burst1.csv`](data/3a1-20261211T034757Z-burst1.csv)) |
| **Script stalls** | 03:48:19 onwards | The wait loop required 8 `upload` rows, but a burst is the seed plus **7** uploads (`--burst=7`), so the loop never finished. Burst 2 was never sent, and the worker stayed paused. |
| Burst 1's verify phase fails (expected while paused) | ~03:53 | verified (CSV footer: `verify_status ok=0 [200=8]`, "data check: FAIL"). The records were still `pending` because no worker ran. This is not data loss (section 2, H3a.5). |
| Stall found and script stopped | 14:32 | orchestrator |
| KEDA external metric while paused | 14:33:1x | verified: **8** ([`3a1-…-keda-metric-paused.json`](data/3a1-20261211T034757Z-keda-metric-paused.json)) |
| **T_unpause** (annotation removed) | 14:33:18.9 | verified |
| Deployment 0 → 1 (`KEDAScaleTargetActivated`) | 14:33:35 | verified (`-unpause-deploy.log`, events) |
| HPA `SuccessfulRescale` "New size: 2; external metric … above target"; Deployment 1 → 2 | 14:33:38 | verified (events, `-unpause-hpa-poll.log`: desired 2, current 1, averageValue 8) |
| 2/2 Ready | 14:33:39 | verified |
| KEDA metric 0 | by 14:33:45 | verified (hpa-poll `keda=0`) |
| HPA `SuccessfulRescale` "New size: 1; All metrics below target"; pod `…-pbj9t` Killing | 14:38:42 | verified (events) |
| Pre-flight before 3b | 14:39 | verified: ScaledObject not paused, HPA 1, worker 1/1, `GET /api/images/AAAA…` 404, no Fired alerts |
| **T0** (3b injection: `kubectl exec deploy/api … enqueue("A"*22)`, printed `sent`) | 14:39:43.7 | verified |
| `WorkerStuckJob` Fired | 14:44:03 | verified ([`alerts.tsv`](data/3b-20261211T143940Z/alerts.tsv)) |
| `WorkerStuckJob` Resolved | 15:04:04 | verified |

**Deviations from the plan:**
1. **The paused period was 10 h 45 min, not about 75 s.** The cause was the script bug
   above. Real uploads made in that window waited in the queue, where messages live for
   7 days. **KEDA's reading of 8 at unpause equals the seed + 7 burst uploads, so there were
   no other uploads in that window** (verified: metric value). The worker was unavailable
   for the whole window, which is outside what the owner approved (a pause of about 75 s).
   It is reported here as an orchestrator error. Fix for the next run: a hard timeout on
   every wait loop, with the unpause in an `EXIT` trap.
2. **One burst (8 jobs), not two (16).** With 16 jobs the HPA would have computed
   ⌈16/5⌉ = 4 and been capped at max 3. That cap is not shown; it is design-verified only.
3. **The `-hpa-poll` and `-unpause-deploy` logs come from a manual unpause step** run after
   the script was stopped, not from the script's own loops. The same queries were used.
4. **The planned 2 min HPA-poll window and 6 min pod-poll window were not run as written.**
   The pod poll ran during the paused period; the file is trimmed to the first 12 min, which
   showed only the old pod, then no pods. Scale-in evidence comes from events and the
   deploy log.
5. The capture script's alerts API version changed from `2023-07-12-preview` (which doesn't
   exist) to `2019-05-05-preview`, as in experiment 2.

## 2. Hypotheses: 3a-1

| # | Result | Evidence |
|---|---|---|
| H3a.1 pause works within 30 s, clean SIGTERM | **Confirmed.** PAUSED=True and SPEC 0 at 03:48:05, about 1 s after the annotation. The pod logged `shutdown requested` at 03:48:06.4 (from the orchestrator's worker log, not archived: it holds image IDs) and was gone by 03:48:08, with no restart. | verified |
| H3a.2 16 jobs wait, no pod while paused | **Partly run.** Only burst 1 was sent: 8 of 8 got 201, and no worker pod existed while paused. That is 8 jobs, not 16 (deviation 2). | verified (burst1 CSV, pod poll) |
| H3a.3 KEDA resumes 0 → 1 within 30 s | **Confirmed.** 0 → 1 at 14:33:35, **16 s** after the unpause. | verified |
| H3a.4 prediction: no scale-out | **Refuted, the better outcome.** The HPA's first reading after activation still saw the whole backlog (averageValue 8 with 1 current replica), so it computed ⌈8/5⌉ = 2. Deployment 1 → 2 at 14:33:38, and **A1 is observed once** (paused backlog, timing-dependent, not live traffic). The plan's "no scale-out" reasoning holds only when a worker is already running: then a small burst drains inside one 15 s HPA sync. Starting from zero, KEDA activates one pod and the HPA reads the full queue before that pod has drained it (design-verified from this one run). | verified (events, hpa-poll) |
| H3a.5 no data loss | **Partly confirmed: no loss by counters; readiness untested.** `worker_jobs_total` by pod: `…-pbj9t` ok = **8**, `…-z2cj5` ok = 0, and every non-ok result was 0 ([`3a1-…-promql-worker-jobs-by-pod.json`](data/3a1-20261211T034757Z-promql-worker-jobs-by-pod.json)). Burst 1's own verify failed only because it ran while paused. A later check that all 8 records are `ready` was not done (the CSV has no IDs), so "ready" is design-verified: the `ok` result is counted after the status update. The per-ID duplicate check (16 unique IDs) was not done: the second pod processed 0 jobs, so a duplicate would need the first pod to process a job twice, and its count is exactly 8. | verified (counters); ready design-verified |
| H3a.6 if it scaled, it scales back within 300 s + 30 s of the queue emptying; clean termination | **Confirmed.** The queue was empty by 14:33:45, and the scale-in to 1 came at 14:38:42, **297 s** later. The `Killing` event is recorded. That pod's `shutdown requested` line was not captured (its log stream wasn't recorded). | verified (events); clean exit untested |
| H3a.7 (a) KEDA metric while paused | **Confirmed:** 8, equal to the jobs waiting. KEDA serves the metric while paused. | verified |
| H3a.7 (b) HPA desired follows the formula | **Confirmed for scale-up;** scale-down shows the stabilization. At 14:33:38, current 1 and averageValue 8 give ⌈1 × 8/5⌉ = **2** = desired. From 14:33:52, averageValue 0 gives a raw recommendation of 1, but desired stayed 2 until 14:38:42. That is the HPA's 300 s scale-down stabilization (the highest recommendation in the window wins). The formula describes the raw recommendation, not the stabilized desired value. The plan's "every sample" wording misses this. | verified (hpa-poll) |
| H3a.7 (c) first HPA sample ≤ 5 (the race model) | **Refuted.** The first sample after the unpause read averageValue **8** (14:33:38, `-unpause-hpa-poll.log`). The HPA read the queue before the first pod had drained any of it, so the plan's race model (\"the HPA reads after the drain\") is wrong for a start from zero. | verified (hpa-poll) |

**Finding: the second pod did nothing.** `…-pbj9t` started first (Ready 14:33:36) and
processed all 8 jobs (per-pod counters). KEDA's reading fell to 3 at 14:33:38 and to 0 by
14:33:45. The second pod (Ready 14:33:39) did no work (its counter stayed at ok 0). The scale-in
then removed `…-pbj9t`, the pod that had done the work. Nothing was lost, since the queue
was empty. The lesson: for small, fast jobs the backlog is gone before a scale-out takes
effect. Queue-based autoscaling pays off under sustained load, not for short spikes.
This is design-verified.

**PromQL gotcha (observed live, not archived; the mechanism is design-verified).** An
instant query of `sum by (result) (increase(worker_jobs_total[10m]))` at about 14:35
returned `ok 0`, even though the per-pod counter shows 8. The likely cause: the pod's first
scraped sample was already 8, because it did its work within seconds of starting. That
leaves `increase()` no earlier sample to subtract from. (The archived per-pod series starts
at 14:34:30 for both pods, which is consistent with this but doesn't prove it.) Per-pod raw counters show the
truth. Short-lived pods under-report in `increase()`/`rate()`. This matters for any
dashboard or alert on job counts from autoscaled workers.

## 3. Hypotheses: 3b

| # | Result | Evidence |
|---|---|---|
| H3b.1 injection with only the api's identity and code | **Confirmed.** The `kubectl exec` printed `sent` with exit 0 (orchestrator's run output, not archived). No new role or code was needed. | verified |
| H3b.2 4 transient failures about 60 s apart, then give up and drop | **Confirmed.** `attempt=1..4` at T0 + 5.1 s, 65.3 s, 125.6 s and 185.8 s, then `giving up … after 5 attempts` and `no longer exists; dropping job` at T0 + 246.0 s. No 6th attempt and no restart. PromQL cross-check over a 5m window ([`promql-results-5m.json`](data/3b-20261211T143940Z/promql-results-5m.json)): `error` peaks at 4.07 and `poison` at 1.02, both within ±1 of 4 and 1. | verified ([`worker-log-poison-lines.txt`](data/3b-20261211T143940Z/worker-log-poison-lines.txt)) |
| H3b.3 gauge: 4 at T0 + 3.0–3.7 min, 5 at T0 + 4.0–4.7 min, 0 by T0 + 6.5 min | **Confirmed.** The 30 s Prometheus series ([`promql-max-dequeue.json`](data/3b-20261211T143940Z/promql-max-dequeue.json)) reads **4 at 14:43:10** (T0 + 3.45 min) and **5 at 14:44:10** (T0 + 4.45 min), and is **0 by 14:45:40** (T0 + 5.95 min). All three are inside the predicted windows. The 1-min `poll.log` showed each step about one interval later. | verified |
| H3b.4 `WorkerStuckJob` Fired within 7 min (expected 3–5) | **Confirmed:** T0 + **4 min 20 s**. Notification delivery is untested: the action group has no email receiver. | verified (`alerts.tsv`) |
| H3b.5 Resolved between T0 + 20 and T0 + 28 min | **Confirmed:** T0 + **24 min 21 s**. | verified |
| H3b.6 no side effects | **Confirmed.** HPA 1/1 at every poll. `GET /api/images/AAAA…` returned 404 before and after. `max(worker_max_dequeue_count)` was 0 from T0 + 6.5 min, so the message was gone. | verified (poll.log) |

## 4. Follow-ups

- **Script safety (orchestrator error, deviation 1).** Every wait loop in an experiment
  script needs a timeout, and the restore step (unpause) belongs in an `EXIT` trap. Before
  starting, the script's wait conditions are checked against the load generator's actual
  output format.
- **Re-run 3a under live traffic (open-loop burst, no pause)** to show scale-out without an artificial backlog, plus a 16-job variant for the max-3 cap. A1 is observed once with a paused backlog. The owner decides whether that is enough for M4.
- **GitHub schedule drift (verified, [`data/aks-power-scheduled-runs.tsv`](data/aks-power-scheduled-runs.tsv)).**
  The `aks-power` "nightly" stop is scheduled at `17 6 * * *` (06:17 UTC). Its last 10
  scheduled runs started between 48 min late (12-03 07:05) and 16 h or more late (12-10 22:32), and 12-01 has no run of its own (the 12-02 02:12 run may be its slot, about 20 h late).
  Since 12-04, every run started 8–16 h late. So the cluster has been running most of each
  day: an M4 known gap, for cost.
- **Load templates** are still installed. Remove them with `kubectl delete -k
  deploy/manifests/experiments` (ask).
