# Experiment 5: model endpoint down (M-AI)

Status: **planned; not run.** Acceptance criterion: `docs/m-ai-plan.md` B7 and "Experiment 5:
time-to-thumbnail" (D-045). Written 2026-12-17 UTC at main `9084e72`, before any run.

While uploads run through the public gateway, the worker is pointed at a model hostname that
doesn't exist. Uploads, thumbnails and views should keep working; only the AI description
should be missing. The fault then ends by itself and new uploads should get descriptions again.
(AWS equivalent: a worker on EKS calling Bedrock through a broken endpoint, with AWS FIS
ending the fault at a fixed time.)

Files: `run.sh` (the whole run), `fault.sh` (the fault), `manifests/` (the probe Job template),
`analyze.py` (numbers and verdict), tests in `scripts/tests/test_exp05_model_down.py`.

## 1. Hypotheses and predictions

What the code does (design-verified, `app/worker/gyazo_worker/`): the worker writes the
thumbnail and `status=ready` first, then calls the model (`worker.py`, `_handle`). A hostname
that doesn't resolve is a connection error: one retry after 1 s, then `overview_status=failed`,
and the job is deleted (`overview.py`, `call_with_retries`). One worker handles jobs one after
another, so a thumbnail only waits for the overviews of the jobs **in front of** it.

A healthy model call takes about 1.8 s (mean 1.72–1.81 s in `evals/results/history.csv`). A failed one
should take about 1.1 s (the 1 s back-off plus two fast DNS failures). So thumbnails should come
slightly **earlier** during this fault. That sharpens, and doesn't replace, the prediction in
`docs/m-ai-plan.md` ("within a few seconds of the baseline").

| ID | Prediction | Refuted if |
|---|---|---|
| H5.1 | **Uploads and views are unaffected.** In the fault phase 24 of 24 uploads return 201, every `GET /i/<id>` returns 302, every `GET /v/<id>` returns 200. | Any other answer |
| H5.2 | **Only the description is missing.** 24 of 24 fault images reach `status=ready` and `overview_status=failed`. The overview step (failed minus ready) takes 1.0–2.5 s at p50 and at most 5 s. | Any image not `ready`, any overview `ready`, or times outside the range |
| H5.3 | **Thumbnails are not slower.** Time-to-thumbnail p95 is 7–10 s in the baseline and 5–8 s in the fault. | The threshold in section 2 is crossed. Times outside the ranges but under the threshold are recorded as a wrong estimate |
| H5.4 | **No retries, no scale-out.** `max(worker_max_dequeue_count)` stays at 1, the HPA stays at 1 replica, all jobs end `ok`, no alert fires. | Any other value (a second pod during a rollout is normal) |
| H5.5 | **The outage costs nothing.** No model tokens are counted between the rollout of the fault and its end. | Any token or cost growth in that time (`analyze.py`, section 8) |
| H5.6 | **It recovers without anyone.** The worker container restarts within 60 s of the planned end, and at least 7 of 8 new uploads get a description. | No restart within 120 s, or fewer than 7 |

The baseline must have at least 22 of 24 descriptions, otherwise the run stops before the fault.
Images uploaded during the fault keep `overview_status=failed`: nothing retries them later.

## 2. Decision rule: "thumbnails got slower"

Time-to-thumbnail is the time from the upload's 201 to the first `GET /api/images/<id>` that
says `status=ready` (polled every 0.5 s).

**Threshold: fault p95 − baseline p95 > 3 s**, or any accepted fault upload that never gets its
thumbnail. `analyze.py` prints `CROSSED`, `NOT CROSSED` or `INCONCLUSIVE`.

3 s is above the normal noise (the worker sleeps up to 2 s between polls, the probe adds 0.5 s)
and below what one slow model call would cost (15 s timeout).
- **Crossed:** the orchestrator proposes a separate overview queue as a new decision.
- **Not crossed:** this holds only for a model that **fails fast** (here: the name doesn't resolve).
  It does **not** settle D-045's question of a separate overview queue for a **slow or hanging**
  model. That case stays an open known gap (section 4).

## 3. The fault, and why it ends by itself

`run.sh` adds one field to the live worker Deployment: a `command` (`fault.sh`). It starts the
normal worker with `AZURE_OPENAI_ENDPOINT=https://model-down.invalid/` under `timeout`, which
stops it 495 s after the patch. Kubernetes restarts the container, and the same script sees that
the time has passed and starts the worker normally. Any pod created later also starts normally. A
time more than 600 s ahead is ignored, so a wrong clock can't make a long fault.

If the operator's session, laptop or network dies, the fault still ends. **No new IAM, RBAC or
identity is needed.** This is the "self-expiring deadline" that D-045 deferred after experiment
3's 10 h 45 min pause.

| Option | Why not |
|---|---|
| ConfigMap change and restart (the sketch in `docs/m-ai-plan.md` B7) | Same effect on the worker, but stays broken if nobody reverts it |
| Restore Job with a deadline, created before the break | Needs a service account that can patch Deployments (new RBAC) and network access to the API server |
| Pause the real worker and run a broken copy as a Job with a deadline | The copy expires, the pause doesn't |
| NetworkPolicy | Port 443 is shared with storage, and it doesn't expire |
| Remove the worker's model role | An IAM change, and it tests 401/403 instead of an outage |

The normal path **waits for the fault to end by itself**, so every run tests this mechanism. The
script then removes the `command` field, also from an `EXIT` trap.

## 4. Load, steady state and blind spots

**Load:** one probe Job per phase, uploading 4 images at once every 40 s. Bursts are needed:
evenly spaced uploads never queue, so nothing could get slower.

| Phase | Uploads | Expected |
|---|---|---|
| baseline | 24 (6 bursts) | description `ready` |
| fault | 24 (6 bursts) | description `failed` |
| recovery | 8 (2 bursts) | description `ready` |

At most 8 uploads start in any 60 s (the gateway allows 10), and `run.sh` keeps phases at least
75 s apart. Images are synthetic 800×500 PNGs with the run, phase and number drawn on them. That
makes each one unique, which matters: the worker caches descriptions by image bytes, so a
repeated image would be a cache hit and never reach the broken endpoint.

**Steady state:** 1 worker, HPA at 1, queue empty, plus the baseline phase.

**Blind spots**
- **Slow or hanging endpoint: not tested.** About 35 s per job would limit 3 workers to about 5
  jobs a minute, below the upload limit, so thumbnails would queue up. So this is the case most
  likely to need a separate queue, and this run says nothing about it. 429, 5xx and timeouts are
  covered by unit tests only.
- The client's 5 s connect timeout may not cover a slow DNS answer. If CoreDNS is slow for
  `.invalid`, the overview step takes longer than predicted; H5.2 would show it.
- With 24 uploads, p95 is the second-highest value.
- The probe runs inside the cluster, so the Azure load balancer isn't exercised. It doesn't
  follow the redirect to blob storage.
- `GET /v/<id>` proves the page is served. That it shows "Description unavailable." is covered by
  a UI test (`app/web/src/App.test.tsx`), or by opening a fault image by hand.
- Prometheus samples every 30 s, so a short replica or dequeue peak can be missed;
  `workers.log` samples every 10 s.

## 5. Method

Before asking for approval: this plan reviewed and merged, the cluster Running, no other load.

```bash
bash experiments/05-model-down/run.sh check     # read-only, any time
OWNER_APPROVAL="<owner's words, UTC time>" bash experiments/05-model-down/run.sh run
```

About 20 minutes. Start it as a background task (it is longer than a foreground command may be).

1. **Pre-flight (read-only):** worker settled and without a leftover override, HPA at 1, KEDA not
   paused, at least 100m CPU free, clock within 15 s, at least 45 min before the 06:17 UTC stop.
2. Install the probe template; run **baseline**; check it is healthy.
3. Patch the worker. Wait until only faulted pods are left and their log says so.
4. Run **fault**, if at least 350 s of fault time are left.
5. Wait for the fault to end by itself; check the worker restarted normally.
6. Run **recovery**.
7. Remove the `command` field; check the worker is back on the ReplicaSet it had before.
8. Save events and metrics, remove the probe objects, print `summary.txt`.

Each phase starts only after the previous Job has ended, which is after its last upload was
tracked. Every wait has a timeout.

**Checked against real output (2026-12-17 UTC, read-only):** the full pre-flight; the rollout,
ReplicaSet, KEDA and log checks on the live worker; the Job built from the live `smoke` CronJob;
three of the nine PromQL queries.

**Tools in the worker image** (`fault.sh` needs `sh`, `date`, `timeout` and `python`): verified
2026-12-17 from the file list of the public base image, `python:3.13-slim@sha256:7249d558…` (amd64),
which has all four. The live worker digest `6f5704d7…` was pushed by build run 49951375689 from commit
`485d8b2`, whose `app/worker/Dockerfile` uses that base digest and removes only pip.

**Tested with a stub `kubectl`** (`scripts/tests/test_exp05_model_down.py`, also in CI): the order of
changes in a normal run; the undo after a SIGTERM, after a patch that was applied but returned an
error, and after a failed first undo; the content of the patch; the rollout and Job-ended checks on
sample JSON; the H5.5 window.

**Not tested:** everything that really changes the cluster (the patch, the rollout, the restart when
the fault ends, the probe in its image), and the Job-ended check on a real Job.

## 6. Abort and rollback

The script stops and undoes everything if: the baseline is unhealthy (nothing is broken yet),
4 uploads fail in one phase, a wait times out, or it is interrupted. To abort by hand, stop the
script (Ctrl-C or SIGTERM).

**How long clean-up takes:** normally 1–2 minutes. The worst case, with every call running into its
timeout, is:

| Step | At most | Total |
|---|---|---|
| The running command or pause ends | 75 s | 75 s |
| Remove `command`: 5 tries of 2 calls of 60 s, plus 10 s pauses | 650 s | about 12 min |
| Wait for the worker to settle | 273 s | about 17 min |
| Save probe logs and events | 240 s | about 21 min |
| Delete the probe objects | 120 s | about 23 min |
| Read metrics (changes nothing) | 900 s | about 38 min |

The fault itself never lasts that long: it ends by itself 495 s after the patch (plus up to 45 s if
the worker has to be killed).

**If the script dies without its trap,** the fault still ends within 9 minutes of the patch. What stays
behind is harmless but must be removed, **with the owner's approval**:

```bash
kubectl -n gyazo patch deploy worker --type=strategic -p '{"spec":{"template":{"spec":{"containers":[{"name":"worker","command":null}]}}}}'
kubectl -n gyazo delete job -l app.kubernetes.io/name=gyazo-model-probe
kubectl delete -k experiments/05-model-down/manifests
```

A leftover `command` is **not** removed by a later `kubectl apply -k` and may not show in
`kubectl diff`, because apply only manages fields it set itself. Check it directly; this must
print nothing:

```bash
kubectl -n gyazo get deploy worker -o jsonpath='{.spec.template.spec.containers[0].command}'
```

## 7. What the owner approves

One approval covers the whole run. `run.sh` contains the `kubectl` changes, and the repo's "ask"
rules match single commands, not scripts, so **the approval in chat is the gate**. All objects are
in namespace `gyazo`.

| Action | Object | When |
|---|---|---|
| Create | ConfigMap `model-probe-<hash>` (the probe script) | start |
| Create | CronJob `model-probe` (suspended, a template only) | start |
| Create | NetworkPolicy `model-probe` (probe pods only; same egress as the existing `load` policy) | start |
| Create | Jobs `model-probe-baseline`, `-fault`, `-recovery` (1 pod each) | one per phase |
| **Change** | Deployment `worker`: add `command` to the container. **This is the fault.** Rolls the pod | after the baseline |
| **Change** | Deployment `worker`: remove `command`. Rolls the pod | after recovery, or on abort |
| Delete | the 3 Jobs, the CronJob, the NetworkPolicy and the ConfigMap above | end, or on abort |

Also expected: Kubernetes restarts the worker container once when the fault ends.

**Not touched:** IAM, RBAC, service accounts, secrets, KEDA, the api, the gateway, Terraform, any
Azure resource. The probe reads the owner key from Key Vault as the existing `smoke` service
account, like the smoke and load Jobs; nobody handles it. 56 synthetic images stay in storage
until teardown.

**Impact:** for up to 9 minutes new uploads get no description, including the owner's own. Uploading
the same image again afterwards creates one.

**Token cost** (prices from D-043: $0.40 per 1M input, $1.60 per 1M output):

| | Calls | Tokens per call | Total |
|---|---|---|---|
| Expected | 32 (24 baseline + 8 recovery; the fault makes none) | about 900 in, 75 out = $0.00048 | **about $0.015** |
| Upper bound | 112 (all 56 uploads reach the model, each tried twice) | 3,000 in, 250 out (the code's output cap) = $0.0016 | **about $0.18** |

The input figures are estimates (OpenAI's image-token formula, and 2.5k tokens for a full-size
screenshot in D-043); the real count is in `summary.txt`. Compute: no new node expected (75m CPU
needed, 1588m free on 2026-12-17).

## 8. What to record

`run.sh` writes to `data/<RUN>/`:
- `run.log`: times, commit, approval, each gate;
- `baseline.csv`, `fault.csv`, `recovery.csv`: one row per upload (time-to-thumbnail, statuses);
- `epochs.csv`: when the fault was active in every worker, when the fault probe ended, when the
  fault ended, when the undo started;
- `summary.txt`: p50, p95 and max per phase, the threshold verdict, the H5.5 verdict, tokens and cost
  per pod;
- `workers.log`: replicas, HPA, pod condition times and restarts every 10 s;
- `promql-*.json`: dequeue count, queue depth, replicas, jobs, overview results, tokens, cost, edge
  responses by status class;
- `worker-log-*.txt`: failure lines and counts only; `events-gyazo.txt`.

No keys or image IDs are written: the probe doesn't print them and worker logs are filtered before
they reach the disk. Before committing, still search `data/` for `X-API-Key`, `sig=` and
22-character IDs.

**H5.5** is read from the time the fault was active only: `analyze.py` takes the growth of tokens,
cost and failed overviews between those times, also across a restart or for a pod that first appears
later. Zero tokens counts as confirmed only if the same samples show all the failed overviews.

**Deviation from `experiments/README.md`:** it asks for a scripted dashboard screenshot. This run saves
the PromQL data instead, which can be checked and plotted later; a screenshot is optional, by hand.

By hand: the alert check for H5.4 (query in experiment 3, section 5.4), and `results.md` from the
archived data. Its verdict section must:
- give one verdict per hypothesis;
- say that H5.3 and the threshold cover a **fast failure only**;
- keep the slow or hanging model, and D-045's separate-queue question for it, as an open known gap
  with an owner and a trigger.
