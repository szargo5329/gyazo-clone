# M4 experiments 2 and 3: breaking things on purpose

Labels: **verified** (evidence in the repo) and **design-verified** (follows from the code or docs, not measured). Details: `experiments/02-break-storage/results.md`, `experiments/03-saturate-queue/results.md`.

## Why break things at all

Alerts, autoscaling and retries are claims: "if X fails, we will notice and recover." A claim you never tested is a hope. Each experiment states a prediction, breaks one thing, then compares. The surprises are the valuable part.

## Experiment 2: take away one permission

**The question.** The api reaches storage through a managed identity (no keys) with six narrow roles. Remove one: what breaks, how fast, and does alerting notice?
**AWS equivalent.** Detaching one statement from an IAM role on an ECS task or IRSA pod, then watching S3 `PutObject` fail.

```
upload:  client -> Envoy -> api -> blob write  (needs Blob Data Contributor)  -> table -> queue
view:    client -> Envoy -> api -> table lookup + cached signing key -> 302 redirect
```

**What happened (verified).** The owner deleted the Storage Blob Data Contributor assignment.

- About 2 minutes later every upload returned HTTP 500 (role changes propagate eventually, like IAM).
- Views kept working (302): they use the table and a cached key. Least privilege made the blast radius one path, readable from the role list.
- No data was lost: every upload that got a 201 reached `ready`.
- Restore was a Terraform apply through `apply.yml`. The orchestrator approved the gate on the owner's in-session instruction. Uploads recovered about 5 seconds after the run ended. The fix is "re-assert what the code says", not "click in the portal".

Design-verified only: failed uploads should leave no half-written record, because the code writes the blob first, then the table row and queue message (`app/api/gyazo_api/storage.py`).

**Alerts: the important lesson.** The fast experiment rule fired 2 min 48 s after the first failure, and the production **ticket** burn-rate alert about a minute later. The production **page** alert never fired, even with 100% of uploads failing.

Why: a burn-rate alert asks "how much of the error budget has burned over the last hour?", not "how bad is it right now?". The load had run 29 minutes healthy before the fault, so the one-hour average stayed under the page threshold. The plan assumed 3 minutes, so the prediction was wrong; the correction is recorded. This is intended: short blips shouldn't wake anyone, a persistent fault does cross the line (about 8 minutes at this traffic).
**AWS equivalent.** A CloudWatch composite alarm over a long and a short window, or an SLO burn-rate alarm, notifying through SNS.

Gap: the action group has no email receiver. Firing is verified; delivery is **untested**.

**Unplanned finding: a keep-alive race.** Two views failed with 503 before the fault. Envoy reuses upstream connections; uvicorn closes idle ones after 5 s. At one request every 5 s, Envoy sometimes sent into a closing connection. Real low-traffic users would hit this. The fix (longer uvicorn keep-alive) is a known gap, not yet done.
**AWS equivalent.** The classic ALB 502: target keep-alive shorter than the load balancer's idle timeout. The backend must outlast the proxy.

## Experiment 3: saturate the queue

**The question.** Does the worker scale out when jobs pile up, and what happens to a job that can never succeed?
**Background.** KEDA watches queue length. It handles 0 to 1 itself, then drives a standard HPA targeting 5 queued jobs per pod.
**AWS equivalent.** An SQS-depth target-tracking policy for ECS, or KEDA on EKS (the same tool).

### 3a: scale-out (verified)

We paused the worker to 0, sent a burst, then unpaused. A script bug (it waited for 8 rows; the burst is the seed plus 7) left the worker paused about 10.7 hours. Nothing was lost, since the queue keeps messages 7 days. Lesson: every "pause" step needs a timeout and an owner for un-pausing.

On unpause KEDA went 0 to 1 in 16 s. The HPA saw 8 queued against a target of 5, computed 2 pods, and both were Ready 3 s later. But pod 1 had already processed all 8 jobs, and the queue was empty about 6 s after pod 2 appeared. Scale-in followed after the 5-minute stabilization window. This proved criterion A1 ("worker scales above 1") with real uploads, even though the plan had predicted no scale-out. (Graph quirk: PromQL `increase()` on a new pod's counter shows 0.)

**The big lesson.** Queue autoscaling reacts in tens of seconds, so for small fast jobs the backlog is gone before the new pod exists. Autoscaling is for sustained load, not spikes.

### 3b: the poison message (verified)

We injected one message pointing at an image ID with no record. It can never succeed.

- The worker failed and left the message; after the 60 s visibility timeout it reappeared. That is at-least-once delivery.
- On the 5th delivery (about 4 minutes in) the worker dropped it, so one bad message can't block the queue.
- `WorkerStuckJob` fired 4 min 20 s after the send and resolved 24 min after the send. It watches a "poison" counter and the oldest message's delivery count, which climbs 1, 2, 3, 4 as an early warning.
- No side effects: one worker, no record created.

**AWS equivalent.** SQS visibility timeout plus a `maxReceiveCount` redrive policy into a dead-letter queue. **Difference:** this project has no DLQ. A dropped message is counted and logged, not kept. Fine for a missing record; a real system would park it for inspection.

## Operational finding: GitHub cron is best-effort

The "nightly stop" is meant for 06:17 UTC, but scheduled workflows on this repo ran 8 to 16 hours late. Cost control on GitHub cron is unreliable.
**AWS equivalent.** EventBridge Scheduler is punctual. A guardrail that must run on time belongs in the cloud provider's scheduler, not the CI system.

## Check yourself

1. Why did removing one role break uploads but not views?
2. The api failed 100% of uploads. Why didn't the page alert fire, and was that a bug?
3. In 3a the HPA scaled to 2 pods, yet pod 2 did nothing. Why, and when does queue autoscaling pay off?
4. A message has no matching record. What stops it looping forever?

---

Answers:
1. Uploads write a blob (needs that role). Views use the table and a cached key.
2. Burn-rate alerts measure budget spent over a window. 29 minutes of healthy traffic diluted the 1-hour window. Intended, not a bug; the ticket and fast rules fired.
3. Scale-out arrived after pod 1 drained 8 small jobs. It pays off for sustained load.
4. A retry limit: the worker drops it on the 5th delivery (verified in 3b). The alert tells a human.

## Interview angle

"We removed one IAM role on purpose: the failure stayed on one path, alert severity followed budget burn rather than error rate, and Terraform restored it. We also learned queue autoscaling helps sustained load, not spikes." Follow-up: "Your page alert didn't fire at 100% errors; is alerting broken?" No: it is a burn-rate design, and the ticket and fast rules fired.

## Gaps noticed

- Alert delivery untested (no email receiver).
- Keep-alive fix not yet applied or verified.
- Failed-upload "no orphan record" is design-verified only.
- No dead-letter queue.
