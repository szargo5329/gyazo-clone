# M4 experiments 2 and 3: breaking things on purpose

Labels: **verified** (evidence in the repo), **design-verified** (read from code or docs, not measured), **untested**. Details: `experiments/02-break-storage/results.md`, `experiments/03-saturate-queue/results.md`.

## Why break things at all

Alerts, autoscaling and retries are claims; an untested claim is a hope. Each experiment predicts, breaks one thing, then compares.

## Experiment 2: take away one permission

**The question.** The api reaches storage through a managed identity (no keys) with six narrow roles. Remove one: what breaks, how fast, does alerting notice?
**AWS equivalent.** Detaching one statement from an IAM role on an ECS task or IRSA pod, then watching S3 `PutObject` fail.

```
upload:  client -> Envoy -> api -> blob write (needs Blob Data Contributor) -> table -> queue
```

**What happened (verified).** The owner deleted the Storage Blob Data Contributor assignment.

- About 2 minutes later every upload returned HTTP 500 (role changes propagate eventually, like IAM).
- Views kept working (302): they use the table plus a cached key. Least privilege kept the blast radius to one path.
- No data lost: every upload that got a 201 reached `ready`.
- Restore was a Terraform apply through `apply.yml`; the orchestrator approved the gate on the owner's in-session instruction. Uploads recovered about 5 seconds after the run ended. Fix: re-assert what the code says, not click in the portal.

Design-verified only: failed uploads leave no half-written record (blob first, then table row and queue message, `app/api/gyazo_api/storage.py`).

**Alerts: the important lesson.** The fast experiment rule fired 2 min 48 s after the first failure, the production **ticket** burn-rate alert about a minute later. The production **page** alert never fired, even at 100% upload failures.

Why: a burn-rate alert asks how much error budget burned over the last hour, not how bad it is now. The load ran 29 minutes healthy before the fault, so the hourly average stayed under the page threshold. The 3-minute prediction was wrong (correction recorded). This is intended: blips shouldn't wake anyone, while a persistent fault crosses the line (about 8 minutes at this traffic).
**AWS equivalent.** A CloudWatch composite alarm over a long and a short window, notifying through SNS.

Gap: the action group has no email receiver. Firing is verified; delivery is **untested**.

**Unplanned finding: a keep-alive race.** Two views failed with 503 before the fault. Envoy reuses upstream connections; uvicorn closes idle ones after 5 s. At one request every 5 s, Envoy sometimes sent into a closing connection, so real low-traffic users would hit it. Fix (longer uvicorn keep-alive) is a known gap, not yet done.
**AWS equivalent.** The classic ALB 502: target keep-alive shorter than the load balancer's idle timeout. The backend must outlast the proxy.

## Experiment 3: saturate the queue

**The question.** Does the worker scale out when jobs pile up, and what happens to a job that can never succeed?
**Background.** KEDA watches queue length: 0 to 1 itself, then a standard HPA targeting 5 queued jobs per pod.
**AWS equivalent.** An SQS-depth target-tracking policy for ECS, or KEDA on EKS (the same tool).

### 3a: scale-out

We paused the worker to 0, sent a burst, then unpaused. A script bug (it waited for 8 rows; the burst is the seed plus 7) left the worker paused about 10.7 hours, far outside the owner-approved ~75 s pause; recorded as an orchestrator error. Nothing was lost, since the queue keeps messages 7 days. Lesson: every "pause" step needs a timeout and an owner for un-pausing.

On unpause KEDA went 0 to 1 in 16 s. The HPA saw 8 queued against a target of 5, computed 2 pods, and both were Ready within seconds. But pod 1 had already processed all 8 jobs, and the queue was empty about 6 s after pod 2 appeared. Scale-in followed after the 5-minute stabilization window. Criterion A1 ("worker scales above 1") was observed once, with a paused backlog and real uploads, not under live traffic (timing-dependent); the plan predicted no scale-out. (Graph quirk: PromQL `increase()` on a new pod's counter shows 0.)

**The big lesson (design-verified).** Queue autoscaling reacts in tens of seconds, so for small fast jobs the backlog is gone before the new pod exists. Autoscaling is for sustained load, not spikes. Nothing was lost (verified by counters); records being ready is design-verified.

### 3b: the poison message (verified)

We injected one message pointing at an image ID with no record. It can never succeed.

- The worker failed and left the message; after the 60 s visibility timeout it reappeared (at-least-once delivery).
- On the 5th delivery (about 4 minutes in) the worker dropped it, so one bad message can't block the queue.
- `WorkerStuckJob` fired 4 min 20 s after the send and resolved 24 min after the send. It watches a "poison" counter and the oldest message's delivery count, which climbs 1, 2, 3, 4 as an early warning.
- No side effects: one worker, no record created.

**AWS equivalent.** SQS visibility timeout plus a `maxReceiveCount` redrive policy into a dead-letter queue. **Difference:** this project has no DLQ. A dropped message is counted and logged, not kept. Fine for a missing record; a real system would park it for inspection.

## Operational finding: GitHub cron is best-effort

The nightly stop (06:17 UTC) ran 8 to 16 hours late on GitHub cron; cost control on it is unreliable.
**AWS equivalent.** EventBridge Scheduler is punctual. A guardrail that must run on time belongs in the cloud provider's scheduler, not the CI system.

## Check yourself

1. Why did removing one role break uploads but not views?
2. The api failed 100% of uploads. Why didn't the page alert fire, and was that a bug?
3. In 3a the HPA scaled to 2 pods, yet pod 2 did nothing. Why, and when does queue autoscaling pay off?

---

Answers:
1. Uploads write a blob (needs that role); views use the table and a cached key.
2. Burn-rate alerts measure budget spent over a window; 29 healthy minutes diluted it. Intended, not a bug.
3. Pod 1 drained the 8 small jobs first; it pays off for sustained load.

## Interview angle

"We removed one IAM role on purpose: the failure stayed on one path, severity followed budget burn rather than error rate, and Terraform restored it." Follow-up: "Why didn't your page alert fire at 100% errors?" Because burn-rate alerts average over an hour; the ticket and fast rules fired.

## Gaps noticed

- Open items are flagged inline: alert delivery, keep-alive fix, no DLQ.
