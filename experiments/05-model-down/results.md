# Experiment 5: model endpoint down — results

Status: **run 2026-12-17 02:09–02:25 UTC, written up.** Plan: [plan.md](plan.md). Data:
[`data/5-20261217T020848Z/`](data/5-20261217T020848Z/).

Labels: **verified** (a data file or command output), **design-verified** (read in the code only),
**untested**. All times are UTC.

## Summary

We pointed the worker at a model address that doesn't exist, for about 8 minutes, while a probe kept
uploading images.

- **Uploads, thumbnails and views kept working.** All 24 uploads during the fault were accepted and got
  a thumbnail. Only the AI description was missing. **Verified.**
- **Thumbnails did not get slower.** The p95 went from 6.75 s to 5.66 s, so it was 1.09 s *faster*. The
  agreed limit was 3 s slower. **Verified.**
- **The fault ended by itself.** The worker was running normally 2 s after the planned end, before the
  script changed anything. All 8 uploads after that got a description. **Verified.**
- **All six hypotheses held,** with one wrong estimate: the baseline was a little faster than predicted.

**What this does not show:** what happens when the model is *slow* or *hangs*. This model failed
quickly, which is the easy case (section 5).

## 1. Method in short

The worker first saves the thumbnail, then asks the model for a description. It handles one image at a
time, so a slow model can only delay the thumbnails of images **waiting behind** it. The probe therefore
uploaded 4 images at once, every 40 s.

| Phase | Uploads | Model |
|---|---|---|
| baseline | 24 | normal |
| fault | 24 | address that doesn't resolve |
| recovery | 8 | normal again |

- **The fault:** a temporary start command on the worker, which set the bad address and stopped the
  worker at a fixed time. Kubernetes then restarted it with the normal address.
- **Approval:** the owner, in chat, about 01:56 ("Yes, run it"; orchestrator-reported, `run.log`).
- **Commit:** `54fb3b5` (PR #82). Worker image `sha256:6f5704d7…`, probe image `sha256:7612eb03…`
  (`events-gyazo.txt`).

## 2. Timeline (verified: `run.log`, `worker-log-*.txt`, the CSV files)

| Time | Event |
|---|---|
| 02:09:26–02:12:46 | Baseline uploads |
| 02:13:48 | Worker patched |
| 02:13:51 | First worker with the bad address starts |
| 02:14:08–02:17:28 | Fault uploads |
| 02:22:03 | The time limit stops the worker (exit code 124, as designed) |
| 02:22:05 | Kubernetes starts it again, with the normal address |
| 02:22:14–02:22:54 | Recovery uploads |
| 02:23:58 | Script removes the start command |
| 02:24:02 | Worker is back on the same ReplicaSet as before the run |
| 02:24:57 | Probe objects removed |

**Actual fault duration: 8 min 12 s** (02:13:51 to 02:22:03), within the approved 9 minutes. Until
02:22:06 no worker was ready, so descriptions were unavailable for about 8 min 15 s.

After the run, the orchestrator checked at 02:25: no start command left, worker 1/1, no probe objects
(orchestrator-reported, not archived).

## 3. Measurements (verified: `summary.txt`, the CSV files)

| | Baseline | Fault | Recovery |
|---|---|---|---|
| Uploads accepted (201) | 24 of 24 | 24 of 24 | 8 of 8 |
| Thumbnails ready | 24 | 24 | 8 |
| Description | 24 ready | **24 failed** | 8 ready |
| Views of an image (302) | 204 of 204 | 202 of 202 | 47 of 47 |
| Image page (200) | 24 of 24 | 24 of 24 | 8 of 8 |
| Time-to-thumbnail p50 | 3.62 s | 3.61 s | 4.15 s |
| Time-to-thumbnail **p95** | **6.75 s** | **5.66 s** | 7.24 s |
| Time-to-thumbnail max | 7.21 s | 5.66 s | 7.24 s |
| Description step, p50 / max | 1.55 / 2.09 s | 1.03 / 1.57 s | 1.54 / 1.55 s |

Each image view is also checked once per upload, after its description is final; all 56 returned 302.

Percentiles use the nearest-rank method (always a measured value), so the p50 of an even number of
uploads is slightly lower than the usual median.

**Why faster?** The images of a burst wait for each other. Average time-to-thumbnail by order of
completion in the burst:

| | 1st | 2nd | 3rd | 4th |
|---|---|---|---|---|
| Baseline | 1.31 s | 3.02 s | 4.65 s | 6.37 s |
| Fault | 1.65 s | 2.76 s | 3.97 s | 5.07 s |

Each image in front costs about 1.7 s with a working model and about 1.1 s with the broken one. Failing
took less time than answering: in the worker log, the failures of a burst are about 1.1 s apart, most of
which is the 1 s pause before the retry.

**Decision rule (plan section 2): NOT CROSSED.** Fault p95 − baseline p95 = −1.09 s, limit +3 s.

## 4. Verdicts

| ID | Prediction | Verdict | Evidence |
|---|---|---|---|
| H5.1 | Uploads and views unaffected | **Confirmed** (verified) | 24 of 24 uploads 201, 226 of 226 views 302, 24 of 24 pages 200 (`fault.csv`). No 4xx or 5xx at the gateway during the run (`promql-edge-by-class.json`) |
| H5.2 | Only the description is missing; that step takes 1.0–2.5 s at p50, at most 5 s | **Confirmed** (verified) | 24 of 24 images `ready` with description `failed`; p50 1.03 s, max 1.57 s |
| H5.3 | Thumbnails are not slower | **Confirmed for a fast failure only** (verified) | Limit not crossed. Fault p95 5.66 s, inside the predicted 5–8 s. **Wrong estimate:** baseline p95 was 6.75 s, predicted 7–10 s |
| H5.4 | No retries, 1 replica, all jobs `ok`, no alert | **Confirmed** (jobs and replicas verified; alerts checked by hand, not archived) | Highest dequeue count 1, HPA at 1, 56 jobs `ok` and 0 others. Alerts: see below |
| H5.5 | The outage costs nothing | **Confirmed** (verified) | 0 tokens and $0 while the fault was active, and the same samples show all 24 failed descriptions |
| H5.6 | It recovers without anyone | **Confirmed** (verified) | Restarted 2 s after the planned end (limit 60 s), 8 of 8 new uploads `ready`, all before the script removed the start command |

**The alert check (H5.4)** was done by hand at 02:26:31 and again at 02:27:40, with a read-only query
of Azure Monitor. Both times it returned no alerts for the past day. The same query over 30 days returned the three alerts of experiments
2 and 3, so the query works. This is reported by the agent that ran it. The values behind the alert rules also never came close: no poisoned job,
dequeue count 1, no 5xx. Three of the four rules were on; `EdgeErrorRatioExperiment` is off outside
experiment 2. The query results are not archived.

## 5. Limits

- **Fast failure only.** A name that doesn't resolve fails almost at once: each attempt took about
  0.1 s here, so a failure with its retry and the 1 s pause between them took about 1.1 s. A model that is slow or hangs
  could hold the worker for about 35 s per image. By the plan's estimate, 3 workers would then manage about 5
  images a minute, below the upload limit of 10, so thumbnails would queue up. **Design-verified,
  untested.**
- **D-045's question stays open:** should the description get its own queue? This run only shows that a
  fast failure is no reason for one.
- **One worker.** The HPA never asked for a second one, so this says nothing about several workers or
  about scaling out.
- **Small sample.** With 24 uploads, p95 is the second-slowest one. The recovery phase has only 8, so its
  p95 is simply the slowest.
- **0.5 s steps.** The probe asks every 0.5 s, so a difference below about 0.5 s means nothing. The worker
  also pauses up to 2 s when its queue is empty, which explains why the 1st image of a burst varies.
- **The probe ran inside the cluster,** so the Azure load balancer was not part of the test.
- **The text "Description unavailable."** was not looked at in a browser during the run. A UI test covers
  it; here we only know the page returned 200.

## 6. Tokens and cost (verified: `promql-tokens.json`, `promql-cost.json`)

| Phase | Descriptions | Input tokens | Output tokens | Cost |
|---|---|---|---|---|
| Baseline | 24 | 21,864 | 1,306 | $0.0108 |
| Fault | 0 | 0 | 0 | $0 |
| Recovery | 8 | 7,288 | 432 | $0.0036 |
| **Total** | **32** | **29,152** | **1,738** | **$0.0144** |

The plan expected about $0.015. That is 911 input and 54 output tokens per image, about $0.00045. The cost
is the worker's own figure (tokens × list price), not the Azure bill.

## 7. Surprises and lessons

- **A broken dependency can make a system faster.** Nothing looked slow during this outage. Latency
  alone would not have shown it; the count of failed descriptions did.
- **No alert fired (checked by hand, section 4), and none was going to.** We have rules for errors at the gateway and for stuck jobs,
  but none for failed descriptions (`observability/rules/slo.yml`). In a real outage like this, nobody
  would be told.
- **Failed descriptions stay failed.** Nothing tries again after the model is back. The 24 fault images
  keep `overview_status=failed` (design-verified: a job is deleted after its description fails).
- **A fault with a built-in end works.** In experiment 3 a script error left the worker paused for 10 h
  45 min. Here the end did not depend on the script at all.
- **The baseline estimate was too high** because it assumed 1.8 s per description, the average from the
  evals. The description step took about 1.5 s here.

## 8. Follow-ups

Nothing new is decided here.

| Item | Owner | Trigger |
|---|---|---|
| **Open known gap:** a slow or hanging model, and whether the description needs its own queue (D-045) | orchestrator | Proposed: M-AI close. Test it, or carry it to the M9 known gaps with a reason |
| No alert for failed descriptions | orchestrator proposes, owner decides | Proposed: M-AI close |
| Failed descriptions are never tried again | orchestrator | Proposed: M-AI close (accept and document, or fix) |
| Make self-ending faults the rule for experiments (already deferred by D-045) | owner | M-AI retro |

## 9. Notes on the data

- **Checked before publishing:** no keys, tokens, image IDs, image or page URLs, subscription or tenant
  IDs, or e-mail addresses in `data/`.
- **One change to the raw data:** in `events-gyazo.txt`, the internal pod IP addresses in two api readiness
  events from before the run were replaced by `<pod-ip>`.
- `events-gyazo.txt` covers the last hour, so it also shows two deployments from before the run.
- **Deviation from `experiments/README.md`:** no dashboard screenshot; the PromQL files replace it.
