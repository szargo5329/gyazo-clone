# SLOs and alert runbook

The alert rules themselves are in [`rules/slo.yml`](rules/slo.yml). That file is the single
source: `promtool` tests it in CI ([`rules/slo_test.yml`](rules/slo_test.yml)), and Terraform
deploys it as Azure Monitor Prometheus rule groups (`infra/terraform/modules/monitoring`).
Decisions: D-039 and D-040 in `docs/decisions.md`; criteria A3, A4 and A6 in `docs/m4-plan.md`.

## SLO: edge availability

| | |
|---|---|
| **What users get** | Uploads and image views work |
| **SLI** | The share of requests on the public HTTPS listener (Envoy, `https-10443`) that are **not** 5xx |
| **Series** | `envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}`, split by `envoy_response_code_class` |
| **Target** | **99.5 % over 30 days.** The error budget is 0.5 %: about 3.6 h of total outage, or 1 bad request in 200 |
| **Not errors** | 4xx, including 429 (rate limit), 413 (body too large) and 401 (bad key) |

Why the SLI is measured at the edge and not in the api: in experiment 1 the api's own
metrics recorded no 5xx while clients got Envoy 503s. In experiment 2's pre-fault period,
Envoy returned 503s that the api never saw (keep-alive race). Measuring at Envoy counts what
clients actually experience.

**Known limits.**
- The SLI is per listener, so every route on HTTPS counts, not only `/upload` and `/i/<id>`.
- It is blind at zero traffic: a ratio of 0/0 never fires. Experiment 2's pre-flight saw
  0 background requests. A synthetic probe would close this gap (M4 known gap); D-045 left it
  to the owner, because it has a running cost.
- Envoy only sees requests that reach it. An Azure Load Balancer or DNS failure is invisible
  to it.
- A view ends at Envoy with the 302 to Blob Storage, so a failure fetching the image itself
  after the redirect is invisible too (D-045; `docs/spec.md`, success criterion 3).

## Alerts

| Alert | Severity | Fires when | Meaning |
|---|---|---|---|
| `EdgeAvailabilityBurnRateCritical` | **page** (Azure Sev1) | 5xx ratio > 7.2 % (14.4× burn) over **both** 1h and 5m | 2 % of the monthly budget gone in an hour; at this rate it is all gone in about 2 days |
| `EdgeAvailabilityBurnRateHigh` | **ticket** (Sev2) | 5xx ratio > 3 % (6× burn) over **both** 6h and 30m | 5 % gone in 6 hours; all gone in about 5 days |
| `EdgeErrorRatioExperiment` | experiment (Sev3) | 5xx ratio > 10 % over 2m, for 1m | Fast rule for failure experiments only. Terraform keeps it disabled (`experiment_alerts_enabled = false`) outside experiments |
| `WorkerStuckJob` | **ticket** (Sev2) | a job was poisoned in the last 10m, **or** a queue message has been delivered more than 3 times | A job can't be processed |
| `WorkerOverviewFailing` | **ticket** (Sev2) | over 10m, more than half of the AI description attempts failed (cache hits not counted) **and** at least 3 failed; for 2m | The model is unreachable or rejecting calls: new images get no description (D-054). A burst of undecodable or oversized images also counts as failed; the exception type in the log tells them apart |

All alerts notify action group `ag-gyazo-dev` and resolve on their own. **The group has no
receivers yet**, so alerts are visible only in the Azure portal (M4 known gap).

**Why two windows (multi-window, multi-burn-rate; Google SRE workbook, ch. 5).** The long
window proves a real share of the budget is gone. The short window makes the alert stop
soon after recovery. Experiment 2 showed the trade-off: after 30 min of healthy traffic, a
6-minute 33 % outage raised a **ticket** but not a **page**. The 1h window needs about
8 minutes at that error rate to pass 7.2 %. Short, self-healing incidents don't wake anyone.

## Runbook

### Edge availability alert (page or ticket)

1. **Scope it.** Is it uploads, views, or everything? In the `gyazo-red-dev` dashboard,
   check the API row error ratio by route. The api-side query is
   `sum by (route, status_class) (increase(http_requests_total[5m]))`.
   - **5xx at the edge but not in the api** means Envoy is producing them: no healthy
     upstream, an upstream reset, or a timeout. Check `kubectl -n gyazo get pods` (is the
     api Ready?) and the Envoy access log
     (`kubectl -n envoy-gateway-system logs <envoy-edge pod> -c envoy`, used in experiment 2; filter
     `response_code>=500`; the `response_flags` field gives the cause, e.g. `UC` =
     upstream connection reset, `UH` = no healthy upstream).
   - **5xx in the api** means a dependency is failing. Look at the api log for the
     exception.
2. **Uploads fail but views work:** probably blob write access. Check the api identity's
   roles: `az role assignment list --assignee <api principal ID> --all -o table` (this form ran in
   experiment 2's pre-flight; don't add `--role`, which crashes this CLI with `--all`) should list 6, including *Storage Blob Data Contributor* on container `images`. A missing role is
   restored by running `apply.yml` (Terraform owns every assignment). See experiment 2:
   access stopped about 2 min after the role was removed, and came back about 40 s after it
   was restored.
3. **Everything fails:** check whether the cluster is running
   (`az aks show -g rg-gyazo-dev -n aks-gyazo-dev --query powerState.code`), then the
   Gateway (`kubectl -n edge get gateway`) and the certificate
   (`kubectl -n edge get certificate`).
4. **Sporadic 503 with `UC` at low traffic:** this is the Envoy-to-uvicorn keep-alive race
   (experiment 2, section 4). The fix, uvicorn `--timeout-keep-alive 75` (above Envoy's
   idle timeout), is live since M-AI (#70, `app/api/Dockerfile`); a run with 0 `UC` resets
   is still to be seen (M9). If it recurs, check that the flag is still set.
5. After the fix, confirm the alert resolves. Every rule auto-resolves only after its condition
   has been false for 10 min (`time_to_resolve = "PT10M"` in
   `infra/terraform/modules/monitoring/alerts.tf`). So expect the page alert to resolve about
   15 min after recovery (its 5m window clears, plus 10 min). That is design-verified: the
   page rule hasn't fired live. Expect the ticket alert to take up to about 40 min (30m window
   plus 10 min); in experiment 2 it took 25 min 35 s, and the experiment rule (2m window)
   took 12 min 34 s.

### WorkerStuckJob

1. **Which branch fired?** Check `max(worker_max_dequeue_count)`: above 3 means a message
   is still being retried. Check `sum(increase(worker_jobs_total{result="poison"}[10m]))`:
   above 0 means a job was given up.
2. Read the worker log: `kubectl -n gyazo logs deploy/worker | grep -E "transient failure|giving up|dropping"`.
   The log line holds the image ID. Don't paste it into tickets or chat. It is a bearer
   capability for the image.
3. **"no longer exists; dropping job"** means the job pointed at a record that doesn't
   exist, so nothing is lost. That is what experiment 3b injected.
4. **Repeated `transient failure` for real images** means a dependency (blob read, table)
   is failing. Check the worker identity's roles and the storage account.
5. The alert resolves on its own about 20 min after the last poison event: the 10m
   `increase()` window plus the 10 min `time_to_resolve`. In experiment 3b it fired 4 min 20 s after
   the bad message was sent and resolved 24 min 21 s after.

**There is no dead-letter queue.** A dropped job is counted and logged, not kept. A real
system would move it to a DLQ for inspection (the AWS equivalent is SQS `maxReceiveCount`
with a redrive policy).

### WorkerOverviewFailing

Uploads, thumbnails and views keep working; only the AI description is missing (experiment 5).

1. **How bad?** `sum by (result) (increase(worker_overview_requests_total[10m]))`: failed against ok.
   Cache hits don't call the model, so they aren't part of the ratio.
2. Read the worker log: `kubectl -n gyazo logs deploy/worker | grep "overview failed"`. The line
   gives only the exception type (no image ID or content). In experiment 5 (unreachable endpoint)
   it was `RetryableError`: the model call failed after its retries.
3. Check the Azure OpenAI account and deployment in the portal (deployment present, quota, region
   status) and the worker's `AZURE_OPENAI_ENDPOINT` (ConfigMap from the Helm chart). A 401/403
   points at the worker identity's *Cognitive Services OpenAI User* role on the account (Terraform
   owns it; `apply.yml` restores it).
4. A transient failure is retried up to 2 more times, about 2 and 10 minutes later (D-043 retry
   addendum); each retry counts as an attempt here. Images whose third attempt also fails, or that
   fail permanently, keep `overview_status=failed`: nothing retries them after that.
5. It resolves on its own: the 10m window clears after the last failure (or once successes
   outnumber failures), plus the 10 min `time_to_resolve`. In the experiment 5 replay
   (`rules/slo_test.yml`) it fired 9 min after the fault began. Blind spot: a model that fails
   now and then, under half of the attempts, doesn't trigger it.
