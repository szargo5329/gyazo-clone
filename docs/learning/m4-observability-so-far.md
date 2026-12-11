# M4 so far: the big picture

Interim explainer, written mid-milestone. The full `docs/learning/m4.md` comes at M4 close. Labels: **verified** (evidence in the repo), **not yet proven** (designed or planned, not observed).

## What M4 is for

A service you can't see into, you can't run. M4 gives the app eyes (metrics and traces), alarms (alerts tied to a service-level objective, or SLO), and self-adjustment (the worker adds copies of itself when work piles up). Then it proves each of these the honest way: by breaking things on purpose and checking the system reacts the way we predicted.

## The picture

```
 user ──> Envoy edge ──> api ──> blob storage
          (gateway)       │  ──> table (records)
              │           │  ──> queue ──> worker ──> blob / table
              │           │                  ▲
              │           │                  └── KEDA watches queue length,
              │           │                      sets worker replica count
              │           └── traces (spans) ─────────┐
              │               worker traces too ─────┤
              ▼                                      ▼
   Envoy metrics ──> Prometheus ──> SLO alerts     App Insights
                                    ──> email       (one trace per upload)
```

Three signal paths: **edge metrics to alerts** (is the public site healthy?), **traces to App Insights** (where did one request spend its time?), **queue length to KEDA** (does the worker need help?).

## 1. Metrics, SLOs and burn-rate alerts

**What.** We promise "99.5% of public requests are not server errors". The leftover 0.5% is an error budget. An alert fires when the budget is being spent much too fast, judged over a long and a short time window together: the long one proves it is real, the short one lets the alert clear quickly after a fix.
**Why.** Alerting on every error is noise; alerting on budget burn pages you only when users are actually hurt.
**AWS.** CloudWatch alarms (composite alarms can combine two windows) or SLOs in Application Signals, notifying through SNS.
**State.** The rules are written and unit-tested in CI, and deployed (verified). Whether they actually fire, and whether the email arrives, is **not yet proven**; that is experiment 2. One built-in weakness: a ratio of errors to requests is blind when there are no requests, so a dead site with no traffic raises no alert.

## 2. Distributed tracing

**What.** One upload becomes one story: the api receives it, stores it, drops a job on the queue, and the worker picks it up. A queue message has no headers, so the api writes a trace identifier into the message itself and the worker continues the same trace.
**Why.** Without it, "the upload was slow" means searching two sets of logs and guessing which lines belong together.
**AWS.** X-Ray (SQS even carries the trace header for you).
**State.** Verified: a real upload shows up in App Insights as one connected trace of 9 steps across api and worker (`docs/evidence/2026-12-09-m4-observability/README.md`), sent using keyless, identity-based auth rather than a key.

## 3. Privacy in telemetry, and the leak we caught

**What.** An image link is a capability: whoever has the ID can view the image. So IDs must never reach logs or traces, and we scrub them.
**The leak.** We told the Azure monitoring library to skip logs, but this version ignored that setting and read different environment variables, so a few log lines with image IDs were exported. Our unit test had replaced the library's setup call with a mock, so it only proved we passed the setting, never that the library obeyed it.
**The lesson.** Test the seam, not the mock: run the real library code at the point where your assumption meets it, and search the destination for the thing you fear. We found it only because the check searched every column for a known ID.
**AWS.** A CloudWatch agent or ADOT config key that is silently ignored.
**State.** Fixed and verified afterwards (no matching rows on the new upload). Two old rows remain by owner decision, readable only by the owner until retention expires.

## 4. Autoscaling with KEDA

**What.** KEDA watches the queue length and tells Kubernetes how many worker copies to run (1 to 3), using its own narrowly-scoped identity.
**Why.** Work arrives in bursts; a fixed worker count is either wasteful or too slow.
**AWS.** Scaling ECS or EKS on SQS queue depth (KEDA also runs on EKS).
**State.** Auth and wiring are verified (it reads the queue, no errors). Actually scaling up is **not yet proven**, and with real uploads it probably won't be: a worker clears a burst of 16 jobs in seconds, faster than the autoscaler even looks. The owner decided experiment 3a uses real uploads only, so this will likely go in the known-gaps table. In an interview that is a strong story, not an embarrassing one: you predicted from the config numbers that it would not scale at hobby load, and you can say what would make it scale (a sustained backlog, or slower jobs such as the AI overview call). The run still records KEDA's reading and the autoscaler's decision to show the machinery works.

## 5. Failure experiments

**What and why.** Alerts and autoscaling that have never fired are guesses. Each experiment states a prediction with a number, and what result would prove us wrong, then breaks something small and compares. A refuted prediction is a finding, not a failure. AWS analogue: AWS Fault Injection Service game days.
- **Experiment 2:** remove the api's permission to write blobs while load runs. Uploads should fail, the edge error ratio should rise, and the alerts should fire; then we restore the permission through Terraform. Azure says role changes can take up to 10 minutes to apply, so we expect a delay. The load mix had to change so errors are a large enough share of traffic to cross the threshold.
- **Experiment 3:** 3a is real uploads only (pause the worker, queue a burst, resume: nothing lost, scaling probably not triggered). 3b sends one deliberately poisoned message for a non-existent image: it should be retried, then dropped, and the stuck-job alert should fire and later clear (AWS: a dead-letter queue).
- **State:** all planned, none run yet.

## Where to look in the repo

- `docs/decisions.md` D-039, D-040 (the choices and trade-offs)
- `docs/evidence/2026-12-09-m4-observability/README.md` (what was verified)
- `observability/rules/slo.yml` (the alerts)
- `deploy/manifests/keda/keda.yaml` (the autoscaler)
- `app/api/gyazo_api/tracing.py` and `app/worker/gyazo_worker/tracing.py` (traces and scrubbing)
- `experiments/02-break-storage/plan.md`, `experiments/03-saturate-queue/plan.md` (the predictions)

## Check yourself

1. Why alert on error-budget burn rather than on every error?
2. Why does a trace need to be carried inside the queue message?
3. Our test passed but the library still leaked. What did the test fail to exercise, and what would you do differently?
4. If KEDA never scales in your experiments, is the autoscaler broken? What would you say in an interview?
5. Why is "the alert will work" a poor hypothesis, and what does a better one look like?

---

Answers

1. Single errors are normal; burn rate pages only when the budget is being spent fast enough to threaten the objective.
2. Queue messages have no headers, so the only way to link the worker's work to the api request is to put the trace identifier in the message body.
3. It mocked the library's setup, so it never saw what the library did with our setting. Run the library's real config step and assert on the effective result, and search the destination for a known value.
4. Not necessarily. At hobby load the worker drains the queue faster than the autoscaler samples, so no scaling is correct. Say you predicted it from the config, show the wiring is verified, and name what would trigger scaling (sustained backlog, slower jobs).
5. It can't be proven wrong. A better one gives a number and a failure condition, for example "the alert fires within 6 minutes of the first error, refuted if not".

## Interview angle

"I traced one request across an async queue, found that a library was silently ignoring my privacy setting, and fixed it with a test that runs the library's real config rather than a mock. I then designed experiments with falsifiable predictions, including one where I expect the autoscaler not to scale and can explain why." Likely follow-up: "How would you do the same on AWS?" (X-Ray, CloudWatch or Application Signals SLOs, SQS-driven scaling, Fault Injection Service).

## Gaps noticed

- Alert firing, email delivery (no email receiver on the alert group yet) and scale-up under load are not yet proven.
- A1 (scale above 1 replica) will likely stay a known gap with real uploads only.
- `experiments/03-saturate-queue/plan.md` in the exp23 worktree still describes the dropped synthetic-backlog variant (3a-2) and should be updated to match the owner's decision.
