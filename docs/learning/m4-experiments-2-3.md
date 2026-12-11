# M4 experiments 2 and 3: breaking things on purpose

Labels: **verified** (evidence in the repo) and **design-verified** (follows from the code or docs, not measured). Details: `experiments/02-break-storage/results.md`, `experiments/03-saturate-queue/results.md`.

## Why break things at all

Alerts, autoscaling and retries are claims: "if X fails, we will notice and recover." A claim you never tested is a hope. Each experiment states a prediction first, breaks one thing, then compares. The surprises are the valuable part.

## Experiment 2: take away one permission

**The question.** The api reaches storage using a managed identity (no keys), and that identity has six narrow roles. If we remove one, what breaks, how fast, and does our alerting notice?
**AWS equivalent.** Detaching one statement from an IAM role on an ECS task or an IRSA pod, then watching S3 `PutObject` fail.

```
upload:  client -> Envoy -> api -> blob write  (needs Blob Data Contributor)  -> table -> queue
view:    client -> Envoy -> api -> table lookup + cached signing key -> 302 redirect
```

**What happened (verified).** The owner deleted the Storage Blob Data Contributor assignment.

- About 2 minutes later, every upload returned HTTP 500. Azure role changes take a short while to propagate, the same way IAM changes are eventually consistent.
- Views kept working (302) the whole time, because they use the table and a cached key, not that role. Least privilege has a useful side effect: a missing permission breaks exactly one path, and the blast radius is readable from the role list.
- No data was lost. Every upload that got a 201 reached `ready`. Failed uploads left no half-written record, because the code writes the blob first and only then the table row and queue message (design-verified in `app/api/gyazo_api/storage.py`).
- Restore was a Terraform apply through `apply.yml` (the owner's "yes, approve it" released the gate). Uploads recovered about 5 seconds after the run ended. This is the GitOps point: the fix is "re-assert what the code says", not "click in the portal".

**Alerts: the important lesson.** Two alerts fired: the fast experiment rule (2 min 48 s after the first failure) and the production **ticket** burn-rate alert (about 1 minute later). The production **page** alert never fired, even though 100% of uploads were failing.

Why: a burn-rate alert asks "how much of the error budget has this burned over the last hour?", not "how bad is it right now?". The load had run 29 minutes of healthy traffic before the fault, so the one-hour average stayed under the page threshold. The plan assumed 3 minutes of healthy load, so the prediction was wrong, and the correction is recorded. This is intended behaviour: short blips on a quiet service shouldn't wake anyone, but a fault that persists crosses the line (about 8 minutes at this traffic, by the formula in the results).
**AWS equivalent.** A CloudWatch composite alarm on a long and a short window, or an Application Signals SLO burn-rate alarm, notifying through SNS.

Gap: the action group has no email receiver, so nobody was notified. Alert firing is verified; delivery is **untested**.

**Unplanned finding: a keep-alive race.** Two views failed with 503 before the fault even started. Envoy reuses upstream connections; uvicorn closes idle ones after 5 seconds. At one request every 5 s, Envoy occasionally sent a request down a connection uvicorn was closing, and got a reset. The api never saw the request. Real low-traffic users would hit this too. The fix (a longer uvicorn keep-alive, a one-line change) is a known gap, not yet done.
**AWS equivalent.** The classic ALB 502: the target's keep-alive timeout is shorter than the load balancer's idle timeout. The rule is "the backend must outlast the proxy".

## Experiment 3: saturate the queue

**The question.** Does the worker scale out when jobs pile up, and what happens to a job that can never succeed?

**Background.** KEDA watches the queue length and sets the worker's replica count. KEDA itself handles 0 to 1 (activation). From 1 to N it creates and drives a standard Kubernetes HPA with a target of 5 queued jobs per pod.
**AWS equivalent.** An SQS-depth target-tracking policy for ECS or an EKS worker scaled by KEDA (the same tool).

### 3a: scale-out (verified)

We paused the worker to 0 using KEDA's paused-replicas annotation, sent a burst, then unpaused.

- **A script bug.** The script waited for 8 upload rows, but a burst is the seed plus 7. It never saw the condition and left the worker paused for about 10.7 hours. Nothing was lost: queue messages are kept 7 days, and the work would simply have waited. Lesson: any "pause" step needs a timeout and an owner for un-pausing.
- **On unpause (14:33 UTC):** KEDA activated 0 to 1 within 16 s. The HPA then read 8 queued against a target of 5 per pod, computed ceil(8/5) = 2, and had 2 of 2 pods Ready 3 seconds later. The queue was empty about 6 seconds after that.
- **The twist:** the first pod processed all 8 jobs. The second pod arrived after the work was done. Scale-in back to 1 followed after the HPA's default 5-minute stabilization window.

This proved acceptance criterion A1 ("worker scales above 1") with real uploads. We had expected to leave it as a gap, because steady bursts of small jobs drain inside one 15 s HPA sync.

**The big lesson.** Queue-based autoscaling reacts in tens of seconds. For small, fast jobs the backlog is gone before the new pod exists. Autoscaling protects you from sustained load, not tiny spikes. A small gotcha: the PromQL `increase()` on a brand-new pod's counter shows 0, so the new pod looked idle in the graph.

### 3b: the poison message (verified)

We inject one queue message pointing at an image ID that has no record. It can never succeed.

What happened, exactly as designed:

1. The worker failed and did not delete the message. After the visibility timeout (60 s) the queue showed it again, so it was retried. This is at-least-once delivery. The four failures came about 60 s apart.
2. On the 5th delivery (about 4 minutes in) the worker gave up and dropped the message, so one bad message can't block the queue forever.
3. `WorkerStuckJob` fired 4 min 20 s after the send and resolved 24 min later. The alert watches two signals: a "poison" counter, and how many times the oldest message has been delivered. The second signal is an early warning: it climbs 1, 2, 3, 4 before anything is dropped.
4. There were no side effects: one worker throughout, and no record was created for the fake ID.

**AWS equivalent.** SQS visibility timeout plus a `maxReceiveCount` redrive policy into a dead-letter queue. **One difference worth noticing:** this project has no dead-letter queue. A dropped message is only counted and logged, not kept. That's fine for a message pointing at a missing record. A real system would park it in a DLQ to inspect later.

## Operational finding: GitHub cron is best-effort

The "nightly stop" is meant to run at 06:17 UTC, but scheduled workflows on this repo ran 8 to 16 hours late. It really fires mid-afternoon or evening. So cost control based on GitHub cron is unreliable. **AWS equivalent.** EventBridge Scheduler is punctual; GitHub cron is not guaranteed. A cost guardrail that must run on time belongs in the cloud provider's scheduler, not in the CI system.

## Check yourself

1. Why did removing one role break uploads but not views?
2. The api was failing 100% of uploads. Why didn't the page alert fire, and was that a bug?
3. In 3a, the HPA scaled to 2 pods, yet pod 2 did nothing. Why, and when does queue autoscaling pay off?
4. A message has no matching record. What stops it looping forever?

---

Answers:
1. Uploads write a blob (needs that role). Views use the table and a cached key.
2. Burn-rate alerts measure budget spent over a window. 29 minutes of healthy traffic diluted the 1-hour window. Intended, not a bug. The ticket alert and the fast experiment rule did fire.
3. Scale-out arrived after pod 1 had drained 8 small jobs. It matters for sustained load.
4. A retry limit: the worker gives up on the 5th delivery and drops it (verified in 3b). The alert tells a human it happened.

## Interview angle

"We broke least-privilege IAM on purpose and found that the failure was contained to one path, the alert's severity followed budget burn rather than error rate, and we restored via Terraform. We also learned queue autoscaling helps sustained load, not short spikes." Likely follow-up: "Your page alert didn't fire at 100% errors. Is your alerting broken?" Answer: no, it is a multi-window burn-rate design, and the ticket and fast rules did fire.

## Gaps noticed

- Alert delivery is untested (no email receiver on the action group).
- The keep-alive fix is not yet applied or verified (needs a run with 0 `UC` resets).
- The "orphan record" claim for failed uploads is design-verified only; no table or queue counts were taken.
- No dead-letter queue: dropped messages are counted but not kept.
- A ratio alert is blind at zero traffic (from the earlier explainer); the experiment 2 pre-flight showed 0 background requests on the edge.
