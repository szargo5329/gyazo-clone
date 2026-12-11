# M4 observability: interim explainer

Status: interim, written mid-milestone. The full `docs/learning/m4.md` comes at M4 close. Labels: **verified** (evidence in the repo), **design-verified** (read from code or docs only), **untested**, **owner-reported**.

M4 in one paragraph: you can now follow one upload from the browser through the api, across the queue, into the worker, as a single timeline. Alerts watch the public edge and the worker. The worker is set up to add copies of itself when the queue grows. None of this may leak the secret part of an image link into the telemetry.

---

## 1. Tracing across a queue

**Why.** Without traces, "the upload was slow" means grepping two sets of logs and guessing which line belongs to which request. A trace gives one request one ID and shows where the time went.

**Terms.**
- **Span**: one timed step (for example `blob.upload`, 82 ms).
- **Trace**: all spans of one request, sharing one trace ID.
- **Parent**: the span a span was started under. The parent link is what draws the tree.
- **traceparent**: a W3C standard string (trace ID + parent span ID + sampling flag) that carries this context between processes.

**The queue problem.** HTTP carries `traceparent` as a header, so tracing libraries pass it along for free. A storage-queue message has no headers. So in this repo the api writes the `traceparent` into the JSON body of the message (D-040; `app/api/gyazo_api/tracing.py`). The worker reads it back (`propagate.extract` in `app/worker/gyazo_worker/worker.py`, with length limits on the values) and uses it as the parent of its own `queue.process` span. Spans have kinds: `queue.publish` is PRODUCER, `queue.process` is CONSUMER, which is how OpenTelemetry marks the two ends of a messaging hop. A missing or malformed carrier starts a new trace; it never fails the job.

**Evidence (verified).** `docs/evidence/2026-12-09-m4-observability/README.md`, section A2. One upload at 02:07:15Z produced one operation with 9 spans: 4 from `gyazo-api` (`POST /upload`, `blob.upload`, `table.insert`, `queue.publish`) and 5 from `gyazo-worker`. The worker's `queue.process` has `queue.publish` as its parent, so the tree crosses the queue. Queue wait was about 1.9 s (measured); that most of it is the worker's 2 s poll is an inference. A second upload (02:39:51Z) gave the same 9-span chain on the final build.

**AWS equivalent.** X-Ray (or CloudWatch Application Signals). SQS has a built-in `AWSTraceHeader` system attribute that the SDK fills in, so X-Ray links producer and consumer for you. Azure Storage Queues have no such field, which is why we carry it by hand. App Insights is the backend here (D-039), not Tempo.

---

## 2. Privacy in telemetry, and the leak we found

**Why IDs are sensitive.** An image link `/i/<id>` is a capability: anyone who has it can view the image, and the 22-character ID is the only protection. If an ID lands in a log store that other people can read, the image is effectively shared. So IDs must never reach telemetry.

**What the redaction does (D-040).**
- All auto-instrumentation is off, including the Azure SDK's, because it records the storage URL (which holds the ID) after the span starts, so a processor can't scrub it.
- Storage spans are hand-written with fixed names and no ID attributes.
- FastAPI is instrumented explicitly with a hook that scrubs URLs: `/i/{id}`, `/api/images/{id}`.
- Live proof (verified): stored `Url` is `.../i/{id}`, `ClientIP` is `0.0.0.0`, and the properties hold no header or query.

**The leak (verified, evidence README "Finding").** We asked the Azure distro to skip logs and metrics with `disable_logging` and `disable_metrics`. Version 1.8.12 of `azure-monitor-opentelemetry` ignores those and reads the environment variables `OTEL_LOGS_EXPORTER` and `OTEL_METRICS_EXPORTER` instead. So log lines such as `uploaded id=...` went to the `AppTraces` table. Exposure: 6 rows, 2 containing an ID, readable only by the owner, 30-day retention. The owner chose to leave them (a purge needs an IAM role and is irreversible).

**The fix, in three steps.**
1. PR #52 set the two env vars to `none` in the overlay, deployed under D-038 class 3.
2. PR #54 pinned the images built from #51, which adds a code guard that sets them itself.
3. Verified after the fix: 0 `AppTraces` rows and 0 hits for the new ID in a full-column search, while the view request is proven stored.

**The lesson: test the seam, not the mock.** The original unit test replaced `configure_azure_monitor` with a mock and checked that we passed `disable_logging=True`. It passed, because our code did pass it. The bug lived in what the library does next with those arguments, and the mock hid exactly that. The new tests (`app/api/tests/test_api.py` near line 891, `app/worker/tests/test_worker.py` near line 762) capture the call and feed it to the library's real `_get_configurations`, then assert on the effective result. A test must cross the boundary where your assumption meets someone else's code.

A second lesson: the leak only showed up because the A2 check searched every column for the ID. The check was designed to look for the thing we feared, not for the thing we expected.

**AWS equivalent.** A CloudWatch agent or ADOT collector config key that is silently ignored (wrong key name or version), so a log group fills with data you meant to exclude. Same cure: assert on the effective config, and search the store for a canary value.

---

## 3. Keyless auth, KEDA, and alerts

**Entra auth for App Insights (D-039).** App Insights has local auth (ingestion keys) switched off. The api and worker identities hold the role Monitoring Metrics Publisher on that one resource, and the SDK gets tokens through workload identity. Why: a key in a pod is a secret to rotate and leak. Verified: traces arrive with local auth off. AWS: an IAM role (IRSA / Pod Identity) allowed `xray:PutTraceSegments`, instead of access keys.

**KEDA on the queue (D-039).** KEDA scales the worker on queue length (`deploy/manifests/keda/keda.yaml`: 1 to 3 replicas, `queueLength: 5`). KEDA has its own identity (`id-gyazo-keda-<env>`) with Storage Queue Data Reader on the queue only, not the worker's identity, which can write blobs and delete messages. Verified: auth works, HPA reads `0/5` with an empty queue. Scaling under load is **untested** (experiment 3). AWS: ECS or EKS scaling on SQS `ApproximateNumberOfMessagesVisible`, or KEDA's `aws-sqs-queue` scaler with IRSA.

**SLO burn-rate alerts (`observability/rules/slo.yml`).**
- SLO: 99.5% of requests on the public HTTPS listener are not 5xx over 30 days, so the error budget is 0.5%.
- Burn rate = how fast you spend the budget versus the even pace. 14.4x means 2% of the 30-day budget in one hour: page. 6x means 5% in six hours: ticket. Thresholds: 14.4 x 0.005 = 7.2%, 6 x 0.005 = 3%.
- **Why two windows.** The long window (1h, 6h) proves the burn is real and not a blip. The short window (5m, 30m) makes the alert clear soon after recovery; a long window alone stays red for an hour after the fix. Both must be true (`and`). Pattern from the Google SRE workbook.
- **Blind at 0 traffic.** The ratio is errors / requests. With no requests it is 0/0 = NaN, so nothing fires, even if the site is down. A ratio alert needs traffic, which is why experiment 2 runs a load Job. (Follow-up named in the plan: a probe, and a minimum-traffic guard, because the opposite problem exists too: a handful of requests can page.)
- **The experiment rule** `EdgeErrorRatioExperiment`: 2-minute window, above 10%, `for: 1m`, severity "experiment", enabled only while Terraform's `experiment_alerts_enabled` is true. It exists so a 10-minute experiment can fire an alert; the real rules need an hour of window to move.
- **Stuck-job alert** `WorkerStuckJob`: fires when a job was given up (`worker_jobs_total{result="poison"}` rose) or `worker_max_dequeue_count > 3`. A queue message that keeps failing reappears after the visibility timeout with a higher dequeue count. The gauge uses a "peak hold" for visibility timeout plus 30 s: without it the gauge read 0 for about 58 of every 60 seconds, and a 30-second scrape would usually miss it (found in review, D-040). Not covered: a worker that hangs, because it stops reporting.

Alert firing and email delivery are **untested** so far (the evidence README lists A4 and A6 as not yet verified). AWS: CloudWatch alarms (a composite alarm can AND two alarms, like the long and short windows) or SLO burn-rate alarms in Application Signals, notifying through SNS.

---

## 4. What the experiments will test

Read: `experiments/02-break-storage/plan.md`, `experiments/03-saturate-queue/plan.md` in the `gyazo-clone-exp23` worktree. Both are plans, not results; every number below is a prediction (design-verified).

**A falsifiable hypothesis** says what you expect, with a number, and says in advance what result would prove you wrong. "The alert will work" is not falsifiable. "The experiment rule is Fired within 6 minutes of the first 500, refuted if not" is. The plans write a table of these (H2.1 to H2.10, H3a, H3b), and a refuted one is a result, not a failure.

**Experiment 2: remove the api's blob role during load.** AWS analogue: detach the S3 write policy from a pod's IRSA role.
- Time to effect. Azure documents up to 10 minutes for role changes to take effect (cached), so the first 500 may come late, and for a while some uploads may succeed and some fail. The abort bound is 15 minutes.
- Why the load mix had to change. The SLI counts every request on the listener, and only uploads fail. With the old mix (2 views per second, 1 upload per 10 s), full failure is 0.1 / 2.1 = 4.8%, below the 7.2% and 10% thresholds, so the page rule could never fire. New template `load-sparse`: 0.2 views per second plus uploads, so failures are about 33% of requests.
- A surprise predicted from the design: with almost no background traffic, the 1-hour window fills mostly with the experiment's own requests, so all three rules should fire (design-verified prediction), the page and ticket rules possibly before the experiment rule. This contradicts the milestone plan, and is exactly what the run will settle.
- A blind spot the plan admits: real image views go browser to Storage directly (a redirect), so views would break without Envoy or the SLI seeing it.
- The delete is run by the owner, and the restore needs the owner to approve the apply gate, because a role assignment is IAM.

**Experiment 3: saturate the queue.**
- 3a-1: pause KEDA, queue 16 real uploads, unpause. The plan predicts no scale-out beyond 1 replica, which seems backwards. The reason: a fresh worker starts in about 3.6 s and drains 16 jobs in about 6 more seconds, before the HPA (which syncs every 15 s) sees a backlog. It is a race, and real traffic (8 uploads per minute, 0.15 s per job) never builds a queue. So KEDA correctly stays at 1.
- 3a-2 (15 fake jobs to force a backlog): **dropped by owner decision, real uploads only.** So A1's "scales above 1 replica" will most likely stay unproven with real uploads, and goes in the milestone known-gaps table with that reasoning. The run still records the machinery: KEDA's metric reading, the HPA's `desiredReplicas`, pause and resume, and that no data is lost. That shows the wiring works even if it never needs to scale.
- 3b: one poison message (owner approved, "Poison message"). One job for a non-existent image is sent from the api pod with its own identity. It retries 5 times, 60 s apart (the visibility timeout), then is dropped. `WorkerStuckJob` should fire at around 3 to 5 minutes (attempt 4) and resolve about 25 minutes after. AWS analogue: SQS `maxReceiveCount` moving a message to a dead-letter queue (here it is simply dropped).

---

## Check yourself

1. What is the link between `queue.publish` and `queue.process`, and why must we carry it in the message body?
2. Why do image IDs count as secrets, and why is turning off auto-instrumentation part of the fix?
3. What exactly did the mocked unit test fail to test? What does the new test do differently?
4. Why does a burn-rate alert need both a long and a short window?
5. With no traffic at all, does the SLO alert fire when the site is down? Why?
6. Why did the load mix change for experiment 2? What ratio would the old mix give at full failure?
7. Why will KEDA probably not scale the worker above 1 in experiment 3a with real uploads, is that a bug, and what would make it scale?
8. What makes a hypothesis falsifiable? Give one from the plans.

---

## Answers

1. The worker's span has the api's `queue.publish` span as its parent, via a W3C `traceparent` placed in the JSON message body, because queue messages have no headers for tracing libraries to use.
2. An ID in `/i/<id>` is the only protection of a public link, so anyone who can read the telemetry can see the image. The Azure SDK instrumentation records the URL after the span starts, so it cannot be scrubbed in a processor; hand-written spans with fixed names avoid it.
3. It mocked `configure_azure_monitor`, so it only proved we passed the arguments, not that the library honoured them. The new test passes the captured arguments through the library's real `_get_configurations` and asserts the effective setting.
4. The long window shows the budget is truly burning; the short window lets the alert clear soon after recovery. Both must be true.
5. No. 0 errors / 0 requests is NaN, so the condition is never true. A ratio is blind without traffic; hence load Jobs and the idea of a probe.
6. Only uploads fail but every request is counted: 0.1 / (2 + 0.1) = 4.8%, under 7.2% and 10%. `load-sparse` raises it to about 33%.
7. The worker drains about 16 jobs in about 6 s, faster than the HPA's 15 s sync, and real traffic never builds a queue. Not a bug. It would scale with a sustained backlog above 5 messages per replica, or slower jobs (for example the M-AI overview call). With real uploads only, A1's ">1 replica" likely stays a known gap.
8. It states a specific expected outcome, a number and a refutation condition. Example: H2.6, experiment rule Fired within 6 min of the first 500, refuted if not.

---

## Interview angle

"I traced a request across an async queue by carrying a W3C traceparent in the message body and parenting the worker span on the producer span; I proved it with a 9-span trace in App Insights. I also found that a library ignored my config and was exporting log lines with capability IDs, and fixed it with a test that exercises the library's real config step rather than a mock."

Likely follow-up: "How would you do this on AWS?" Answer: SQS carries `AWSTraceHeader` itself, so X-Ray links producer and consumer; the config-ignored class of bug is the same with ADOT or the CloudWatch agent.

Second story (autoscaling): "I predicted from the config numbers that KEDA would not scale on real traffic: the worker drains the queue in seconds, faster than the HPA looks. I explained what would make it scale, a sustained backlog above 5 messages per replica or slower jobs like the AI overview call, and recorded the gap instead of faking a backlog." Predicting non-scaling and explaining the trigger is a stronger answer than "it scaled".

---

## Gaps noticed

- Alert firing, email delivery (no email receiver on `ag-gyazo-dev` yet), and KEDA scaling are untested until the experiments run; the plans' predictions are design-verified only.
- A1 (worker scales above 1 replica on queue length) will likely stay unproven: experiment 3a uses real uploads only (3a-2 dropped by owner decision), and real uploads drain faster than the HPA looks. It belongs in the known-gaps table, with "slower jobs or sustained load" as the close-by trigger.
- Plan for experiment 2 contradicts the milestone plan on whether the 14.4x rule fires (the experiment plan says it can; `docs/m4-plan.md` A4 says only if failures last long). The run will decide; the plan says so.
- The `experiments/03-saturate-queue/plan.md` in the exp23 worktree still describes 3a-2 (and says A1 can only be shown with an artificial backlog); it should be updated to match the owner's decision.
- The KEDA operator annotation (the identity) is a manual step outside Terraform (D-039 known gap).
- `identity/main.tf` has a comment that assumes KEDA peeks the queue, while the KEDA docs say peek is only the `visibleonly` strategy (noted in the experiment 3 plan as a follow-up).
- Telemetry rows with 2 image IDs remain in `AppTraces` by owner decision until retention expires.
