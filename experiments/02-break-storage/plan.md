# Experiment 2: break storage access (M4)

Status: **planned; not run.** Acceptance criterion: `docs/m4-plan.md` A4 (the burn-rate alert
fires in an experiment). Method decision: D-035 (load Job in the cluster), item 5 of the M4
plan (`az role assignment delete`, restore through Terraform).

While open-loop load runs through the public gateway, remove the **api's** blob data role
(`Storage Blob Data Contributor` on the `images` container). Uploads then fail at the first
storage call, Envoy counts the 5xx on its HTTPS listener, and the edge SLO alerts should
fire. Then restore the role with a Terraform apply and watch the alerts resolve.
(AWS equivalent: detaching the S3 write policy from the IRSA role of an EKS pod while a
CloudWatch alarm watches the ALB's `HTTPCode_Target_5XX_Count`; in AWS FIS, roughly an
`aws:iam`-style permission fault.)

Only the api's role is removed. The worker's own blob role (separate identity) stays, so
the queue path keeps working: the worker path doesn't affect edge availability anyway.

## 1. Hypotheses

All numbers come from the code and config at main `12d7fb6` (the commit that enabled the
experiment rule) unless a line says "measured". Each item is checked separately in
`results.md`.

### What happens, step by step (design-verified from code and docs, not observed)
1. `az role assignment delete` removes `azurerm_role_assignment.api["blob_contributor"]`
   (`infra/terraform/modules/identity/main.tf:48-51`, created by the `for_each` at
   `:163-170`). The api identity keeps five other assignments, including **Storage Blob
   Delegator at storage-account scope** (`:54-57`).
2. Azure Storage caches role assignments. Microsoft documents that "it can take up to 10
   minutes for changes to take effect" when roles are assigned or removed (Troubleshoot Azure
   RBAC, "Role assignment changes are not being detected", fetched 2026-12-10). The same page
   warns that group-based managed-identity changes can take hours; that does not apply here,
   because the assignment is direct (`principal_id` of the identity, no group). While the
   cache drains, different storage front ends may disagree, so a mixed period (some uploads
   201, some 500) is possible.
3. `POST /upload` calls `put_image` first (`app/api/gyazo_api/main.py:121`), which is
   `upload_blob` (`app/api/gyazo_api/storage.py:127-134`). Without the role, Storage answers
   403 `AuthorizationPermissionMismatch`. The SDK does not retry a 403, and nothing in the
   route catches `HttpResponseError`, so Starlette returns **500**. `create_record` and
   `enqueue` (`main.py:122-131`) never run: no table row and no queue message for a failed
   upload. The api's own metrics count it as 5xx (`app/api/gyazo_api/metrics.py:93`: an
   exception before the response is a 500).
4. `GET /i/<id>` does **not** touch the blob data plane. It reads the table (role kept,
   `storage.py:142-146`) and signs a SAS with the cached user delegation key
   (`storage.py:161-186`: cached 1 h, refreshed 10 min early). A refresh during the
   experiment still works, because Get User Delegation Key needs the
   `generateUserDelegationKey` action, which the Storage Blob Delegator role grants at account
   scope (Create a user delegation SAS, Microsoft Learn, fetched 2026-12-10). So views keep
   returning **302**. `load.py` doesn't follow redirects (`scripts/load.py:439`), so the
   load only measures the api, never the blob read.
5. `/readyz` pings the table only (`storage.py:188-190`), so the api stays Ready and is never
   restarted. The status route (`main.py:155-169`) also only reads the table and signs.

### Why a new load template is needed (design problem in the existing ones)
The edge SLI counts **every** request on the `https-10443` listener
(`observability/rules/slo.yml:24-36`). Only uploads fail. With the existing `load-steady`
template (2 GET/s + 1 upload/10 s, `deploy/manifests/experiments/cronjob.yaml:74-80`), the
5xx ratio at full failure is 0.1 / (2 + 0.1) = **4.8 %**: below the experiment rule's 10 %
(`slo.yml:96`) and the critical rule's 7.2 % (`slo.yml:52`). Only the 3 % ticket rule could
fire.

Fix (precondition 4.2): a third suspended CronJob template, **`load-sparse`**, written by
`infra-writer` and reviewed like the others:

```
--duration=3000 --get-rps=0.2 --target=view --upload-interval=10 --verify-timeout=180
activeDeadlineSeconds: 3600   # 3000 s load + 180 s verify + margin
```

Uploads stay at 6/min + the seed, under `load.py`'s client cap of 8/min
(`scripts/load.py:88`, `:108-112`) and the gateway's 10/min per IP. At full failure the load
sends 0.1 failing req/s out of 0.3 req/s: a **33 %** 5xx ratio, more than 3× the experiment
threshold, so a partly propagated removal (a third of uploads failing) would still cross it.
The rest of the template (service account `smoke`, the CSI key mount, the `load`
NetworkPolicy, 25m CPU request) is the same as `load-steady`. The duration (3000 s = 50 min)
covers the bounded worst case: 3 min baseline + up to 15 min to the first 500 (abort bound) +
up to 8 min for the alert + about 5 min for the restore apply + up to 10 min for the restore
to take effect + 5 min of recovered steady state = 46 min, leaving 4 min for the owner's gate
approval. That approval's latency is **not bounded** (it waits for a person), so if recovery
comes after the Job ends, start a second `load-sparse` Job for the recovery check
(section 5.4).

### Alert timing (derived)
Definitions: F = time of the first upload 500 (client CSV). Load: 0.3 req/s in total, 0.1
req/s failing at full failure. b = background traffic on `https-10443` without the load:
**measured 2026-12-10 03:35 UTC: 23 requests in the last hour, 3 in the last 30 min** (about
0.006 req/s; `sum(increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1h]))`).
Re-measure in pre-flight (section 4) and recompute; the formulas below are what to recompute.
Every rule group evaluates once a minute (`interval = "PT1M"`,
`infra/terraform/modules/monitoring/alerts.tf:31`). The Envoy PodMonitor scrapes every 30 s
(`deploy/manifests/monitoring/envoy-podmonitor.yaml:50`).

A rule's ratio over window W crosses θ after t seconds of full failure when
`0.1·t > θ · (P_W + 0.3·min(W, B + t))`, where B = 180 s of load before F and P_W = the
background requests in W.

| Rule (`slo.yml`) | Condition | Failure time t needed (at the measured b) | Earliest Fired |
|---|---|---|---|
| `EdgeErrorRatioExperiment` (`:90-103`), severity 3 | 2m ratio > 0.10 for 1m | 0.1·t > 0.1 · 36.8 → **t > 37 s** | F + 37 s + 0–30 s scrape + 0–60 s evaluation + 60 s `for` ≈ **F + 1.6 … 3.1 min** |
| `EdgeAvailabilityBurnRateCritical` (`:46-64`), severity 1, no `for` | 1h and 5m ratio > 0.072 | 1h: 0.1·t > 0.072 · (23 + 54 + 0.3·t) → t > 71 s; 5m (load in the window = min(300, B + t) = 180 + t s): 0.1·t > 0.072 · (2 + 0.3·(180 + t)) → t > 51 s; so the 1h window governs: **t > 71 s** | **F + 1.2 … 2.7 min** |
| `EdgeAvailabilityBurnRateHigh` (`:67-85`), severity 2, no `for` | 6h and 30m ratio > 0.03 | 30m: t > 19 s; 6h: depends on the 6h background (at 140 requests: t > 64 s) | **F + 1.1 … 2.6 min** |

So at today's traffic **all three rules should fire**, and the page and ticket rules (no
`for`) may fire **before** the experiment rule. This contradicts the M4 plan's expectation
(A4: "the 14.4× rule only if failures last long enough"): with almost no other traffic, the
1-hour window holds mostly the experiment's own requests, so it fills as fast as the short
one. If pre-flight measures much more background traffic (P_1h above about 600 requests), the
critical rule won't fire within 10 min. Recompute before the run.

Azure Monitor's ingestion and evaluation add latency on top (not documented as a number;
untested here). The bound below allows 3 min for it.

Resolution: every rule resolves automatically after its condition has been false for
`time_to_resolve = "PT10M"` (`alerts.tf:52-56`; meaning design-verified from the azurerm
docs only). With the load still running after recovery at R (last 500):
- experiment rule: errors in the last 2 min drop below 3.7 within about 84 s → Resolved about
  R + 12 min;
- critical rule: the 5m window clears in about 4 min → Resolved about R + 15 min;
- high rule: its 30m window keeps the fault's 60–120 errors for up to 30 min → Resolved about
  R + 41 min. This one depends on traffic after R: the load Job may end only a few minutes
  after R, and from then on the 30m ratio is the fault's errors over whatever requests remain
  in the window (the load's, plus the tiny background), so it stays above 3 % until the
  errors themselves leave the window. Bound: **R + 50 min** (30 min window + up to 1 min
  scrape/evaluation + 10 min `time_to_resolve` + about 9 min ingestion and rate-extrapolation
  slack).

### Hypothesis table

| ID | Prediction | Refuted if |
|---|---|---|
| H2.1 | **Time to effect ≤ 10 min:** the first upload 500 comes within 10 min of the `az role assignment delete` (Microsoft: "up to 10 minutes"). Expected a few minutes. A mixed period (201s and 500s interleaved) may follow; its length is recorded. | No 500 within 10 min of the delete (the run is aborted at 15 min, section 6) |
| H2.2 | **Failure mode:** once propagated, **every** upload fails with **HTTP 500** from the api (not 503, not a timeout), at about normal upload latency (no retries on 403). Primary evidence: the `load.py` CSV. | Any other status or error class for failed uploads, or upload p95 latency in the fault > 1 s |
| H2.3 | **Views and the api are unaffected:** 100 % of `GET /i/<seed>` return 302 for the whole run; the api is never NotReady and restarts 0 times. | Any non-302 view, a readiness failure, or an api restart |
| H2.4 | **No partial writes, no data loss:** a failed upload leaves no record and no job; every upload that got 201 (before, during the mixed period, after) reaches `ready` (`load.py` "data check: PASS", exit 0); `worker_jobs_total` non-ok results stay 0. | Data check FAIL, or any `error`/`poison`/`invalid`/`malformed` job during the run |
| H2.5 | **SLI ratio:** at full failure the edge 5xx ratio over 2 min on `https-10443` is **0.30–0.34** (0.1 / (0.3 + b)); the api-side ratio (`http_requests_total`) is in the same range. Edge and api-side 5xx counts agree within one scrape interval of loss (unlike experiment 1, the api itself returns these 5xx). | Peak edge ratio < 0.10, or edge 5xx with no api-side 5xx |
| H2.6 | **The experiment rule fires:** `EdgeErrorRatioExperiment` is **Fired** in Azure Monitor **within 6 min of F** (derived 2.2–3.1 min + up to 3 min of ingestion slack). | Not Fired within 6 min of F, while the CSV shows full failure |
| H2.7 | **The production rules fire too:** `EdgeAvailabilityBurnRateCritical` and `EdgeAvailabilityBurnRateHigh` are both Fired **within 6 min of F** (at the pre-flight background; recompute first). | Either not Fired within 6 min of F (record which, and the measured P_W) |
| H2.8 | **Recovery ≤ 10 min after the restore apply:** after `apply.yml` reports "Apply complete! Resources: 1 added, 0 changed, 0 destroyed", uploads return 201 again within 10 min and stay 201; no api restart is needed (nothing in the api caches the failure). | Uploads still failing 10 min after the apply, or recovery only after a restart |
| H2.9 | **Alerts resolve:** the experiment and critical rules are **Resolved ≤ 15 min after R** (the last 500); the high rule ≤ 50 min after R (it depends on traffic after R, section 1 "Resolution"). | Any of them still Fired past its bound |
| H2.10 | **Notification:** each Fired and Resolved goes to action group `ag-gyazo-dev` (`alerts.tf:48-50`). Email delivery is checked only if the group has an email receiver (pre-flight); otherwise it is recorded as **untested**. | An email receiver exists and no email arrives for a Fired alert |

## 2. Steady state and how it is measured

Steady state: 0.2 GET/s of `/i/<seed>` return 302, one upload every 10 s returns 201 and
reaches `ready`, the edge 5xx ratio is 0, no alert is firing.

### Primary evidence: client-side CSV from `scripts/load.py`
The `load-sparse` Job (section 1). Same CSV columns and summary lines as experiment 1
(`experiments/01-kill-pod/plan.md` section 2): one row per request, the failure windows, and
the data check. No key and no image ID is ever printed. Time to effect, the mixed period and
recovery come from the `upload` rows (one every 10 s, so ±10 s resolution).

### Secondary evidence: managed Prometheus
Run over the run window with a 30 s step (scripted, section 5.5):

```promql
# Edge SLI, the experiment rule's expression without the threshold
sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443",envoy_response_code_class="5"}[2m]))
  / sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[2m]))
# The critical rule's two windows
sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443",envoy_response_code_class="5"}[1h]))
  / sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1h]))
sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443",envoy_response_code_class="5"}[5m]))
  / sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[5m]))
# The high rule's two windows
sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443",envoy_response_code_class="5"}[6h]))
  / sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[6h]))
sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443",envoy_response_code_class="5"}[30m]))
  / sum(rate(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[30m]))
# Edge responses by class (counts per 30 s step)
sum by (envoy_response_code_class) (increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1m]))
# api-side, by route and class (dashboard "Error ratio" uses the ratio of these)
sum by (route, status_class) (increase(http_requests_total[1m]))
sum(rate(http_requests_total{status_class="5xx"}[2m])) / sum(rate(http_requests_total[2m]))
# Worker unaffected (set the range to the run length, e.g. [60m])
sum by (result) (increase(worker_jobs_total[60m]))
# api restarts and readiness (kube-state-metrics; both series exist, checked 2026-12-10)
max(kube_pod_container_status_restarts_total{namespace="gyazo",container="api"})
min(kube_deployment_status_replicas_available{namespace="gyazo",deployment="api"})
```

### Tertiary evidence: Azure Monitor alerts, App Insights traces, Azure activity
- **Fired/Resolved alerts** (Alerts Management REST, read-only; `api-version=2023-07-12-preview`
  per the Alerts - Get All reference):
  ```bash
  SUB=$(az account show --query id -o tsv)
  MSYS_NO_PATHCONV=1 az rest --method get \
    --url "https://management.azure.com/subscriptions/$SUB/providers/Microsoft.AlertsManagement/alerts?api-version=2023-07-12-preview&timeRange=1d" \
    --query "value[?contains(properties.essentials.alertRule, 'prg-gyazo-dev-edge-availability')].{name:name, cond:properties.essentials.monitorCondition, state:properties.essentials.alertState, sev:properties.essentials.severity, fired:properties.essentials.startDateTime, resolved:properties.essentials.monitorConditionResolvedDateTime}" \
    -o table
  ```
  Untested: whether `essentials.alertRule` holds the rule-group ID for Prometheus alerts. If
  the filter returns nothing while the portal shows alerts, drop the `--query` filter, save
  the raw JSON to `$SCRATCH`, and filter by `essentials.targetResource` (the workspace or
  cluster) instead. Per-alert history: `.../alerts/<alertId>/history?api-version=2023-07-12-preview`.
- **App Insights** (Log Analytics query API, as in `docs/evidence/2026-12-09-m4-observability/README.md`):
  ```kusto
  AppRequests | where TimeGenerated between (datetime(<start>) .. datetime(<end>))
  | where AppRoleName == "gyazo-api" and Name == "POST /upload"
  | summarize n = count() by ResultCode, bin(TimeGenerated, 1m) | order by TimeGenerated asc
  AppDependencies | where TimeGenerated between (datetime(<start>) .. datetime(<end>))
  | where AppRoleName == "gyazo-api" and Name == "blob.upload"
  | summarize n = count() by Success, bin(TimeGenerated, 1m) | order by TimeGenerated asc
  ```
  Expected: `POST /upload` 500 rows and failed `blob.upload` spans in the fault window,
  matching the CSV per minute.
- **Activity log** for the delete and the re-create (control-plane times):
  `az monitor activity-log list -g rg-gyazo-dev --offset 2h --query "[?contains(operationName.value, 'roleAssignments')].{op:operationName.value, status:status.value, time:eventTimestamp}" -o table`.

## 3. Blind spots

- **Real image views break, and the SLI can't see it.** A user delegation SAS is only as
  strong as the RBAC of the principal that requested the key: Storage checks that
  principal's permissions on every SAS request (Create a user delegation SAS, "Revoke a user
  delegation SAS"). With Blob Data Contributor gone, the api has no blob read right, so a
  browser that follows the 302 gets **403 from Storage**. That request goes browser →
  Storage directly, never through Envoy, so neither the edge SLI nor `load.py` (no redirect
  following) sees it. Users would see broken images while every alert stays quiet about
  views. Recorded as a finding; checking it would need a request that follows the redirect
  for a real image ID (not in the approved scope).
- **The listener-level SLI counts every route** (`slo.yml:34-36`), so the ratio depends on the
  load mix. That's why the load template matters (section 1).
- **Scrape every 30 s, rule evaluation every 1 min, unknown ingestion delay.** Alert times
  have about ±1.5 min of slack; the CSV is the truth for when failures started and stopped.
- **RBAC cache behaviour is opaque.** The mixed period and time to effect are observed, not
  explained; one run is one sample.
- **Background traffic is someone else's.** Scanners hitting the public IP add to the
  denominator and could add 4xx/5xx of their own. The pre-flight measurement and the
  per-class counts in section 2 show it.
- **Email delivery** depends on the owner adding a receiver to `ag-gyazo-dev`; without one,
  H2.10 is untested.
- **The in-cluster Job skips the Azure LB** (D-030), as in experiment 1.

## 4. Preconditions and pre-flight checks

### 4.1 Before asking for the run
1. This plan reviewed (fresh `reviewer` subagent) and merged; auditor sign-off.
2. **`load-sparse` template** (section 1) added to `deploy/manifests/experiments/cronjob.yaml`
   by `infra-writer`, reviewed, merged. Checks: `kubectl kustomize deploy/manifests/experiments`,
   `kubectl apply --dry-run=server -k deploy/manifests/experiments`, checkov.
3. **Experiment rule enabled:** done. PR #55 (merge commit `12d7fb6`,
   `experiment_alerts_enabled = true` at `infra/terraform/envs/dev/main.tf:106`) applied by
   push run 48459558305 (success). Read back 2026-12-10: all three rules of
   `prg-gyazo-dev-edge-availability` show `enabled: true` (verified). Setting it back to false
   after the run is tracked step 5.6.4; until then the experiment rule can fire on any real
   5xx burst (dev only, severity 3).
4. **Cluster Running:** the nightly schedule stops it. Pre-flight starts it with the
   `aks-power` workflow (D-038 class 2, pre-approved) and confirms `az aks show -g rg-gyazo-dev
   -n aks-gyazo-dev --query powerState.code -o tsv` prints `Running`, then waits until the api,
   worker, Envoy and `ama-metrics` pods are Ready (scrapes resume only then) before any
   pre-flight query.
5. **No apply in flight:** `gh run list --workflow apply.yml --limit 3` shows no run waiting
   at the `apply` gate (a pending push run would otherwise be the one the gate approval hits).
   **Merge freeze:** no PR that touches `infra/terraform/**` is merged from the owner's role
   delete (5.2) until the restore apply (5.4) has finished. Such a merge triggers a push run
   of `apply.yml`, which could be the run that receives the gate approval, or could plan the
   role re-create together with unrelated changes.
6. `$SCRATCH` = the orchestrator session's scratchpad directory (outside the repo). Pod logs
   and raw alert JSON go only there.

### 4.2 Read-only checks right before the run (output goes in `results.md`)
```bash
kubectl -n gyazo get deploy,pods -o wide                     # api 1/1, worker 1/1, Running
kubectl get pods -A --field-selector=status.phase=Pending    # none
kubectl describe node | grep -A8 "Allocated resources"       # scheduler view; allocatable CPU minus
                                                             # requests >= 25m (load Job), else stop.
                                                             # Measured 2026-12-10: 2212m of 3860m
kubectl -n edge get certificate gyazo-tls                    # READY=True
kubectl -n gyazo get cronjob load-sparse smoke               # exist, SUSPEND=True (after 5.0)
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api \
  -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}'   # baseline restarts
RG=rg-gyazo-dev
API_PID=$(az identity show -g $RG -n id-gyazo-api-dev --query principalId -o tsv)
az role assignment list --assignee "$API_PID" --all \
  --query "[].{role:roleDefinitionName, scope:scope}" -o table      # 6 rows (api_roles, main.tf:47-76)
MSYS_NO_PATHCONV=1 az resource show -g $RG -n prg-gyazo-dev-edge-availability \
  --resource-type Microsoft.AlertsManagement/prometheusRuleGroups \
  --query "properties.rules[].{alert:alert, enabled:enabled}" -o table   # all True
az monitor action-group show -g $RG -n ag-gyazo-dev \
  --query "length(emailReceivers)"                           # count only, never the address;
                                                             # 0 -> H2.10 is untested
```
In the Prometheus endpoint (query commands as in section 5.5):
- background P_W: `sum(increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1h]))`, and the same with `[6h]` and `[30m]`. Recompute the table in section 1 and write the predicted fire times into `results.md` **before** the delete.
- no alert of the three is Fired now (alerts query from section 2), and the 2m edge ratio is 0 or empty.
- `up{namespace="gyazo"}` and the Envoy series are present (the scrape works).

**Time budget:** the nightly `aks-power` stop runs at 06:17 UTC (cron `17 6 * * *`, D-025).
This experiment needs up to 50 min of load (R is expected within about 46 min of the Job
start) plus up to 50 min after R for the high rule to resolve, so:
**do not start the load Job with less than 110 minutes left before 06:17 UTC.** (If the high
rule is still Fired when the cluster stops, its Resolved time is recorded later from Azure
Monitor; the rule evaluates in the workspace, not the cluster.) A stop
mid-run looks like an outage; discard and re-run another day. Moving the stop needs owner
approval.

## 5. Method

Steps that change cloud or cluster state are marked **(approved)** with the approval in
section 7. Waits use the Monitor tool (until-loops on a file or a command), never a
foreground `sleep`.

### 5.0 Install the load templates (approved)
From a clean checkout at `origin/main` (report the SHA):
```bash
kubectl apply --dry-run=server -k deploy/manifests/experiments
kubectl diff -k deploy/manifests/experiments           # only the CronJobs and the NetworkPolicy
kubectl apply -k deploy/manifests/experiments          # (approved)
```

### 5.1 Start the load and take the baseline (approved)
```bash
RUN=2-$(date -u +%Y%m%dT%H%M%SZ)
JOB=load-sparse-$(date -u +%s)
D=experiments/02-break-storage/data
date -u +%s > "$SCRATCH/$RUN.start"                    # window start for the capture script
kubectl -n gyazo create job "$JOB" --from=cronjob/load-sparse                   # (approved)
kubectl -n gyazo wait --for=condition=Ready pod -l job-name="$JOB" --timeout=120s
kubectl -n gyazo logs -f "job/$JOB" > "$D/$RUN.csv" &                          # the CSV
API_POD=$(kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api -o name | head -1)
kubectl -n gyazo logs -f --timestamps "$API_POD" > "$SCRATCH/$RUN-api.log" &  # has image IDs
```
Wait (Monitor) until the CSV has a row with `t >= 180` (3 min). Gate: the seed is 201, every
`view` row is 302, every `upload` row is 201, no 429. If not, abort (section 6).

### 5.2 Remove the api's blob role (approved; **the owner runs the delete**)
The orchestrator's session denies `az role assignment delete` and `create` (owner-managed
permission rules), and it must not work around that by other means. So the orchestrator
resolves the values read-only and reports them, and the **owner pastes the delete into their
own terminal**.

Orchestrator, read-only, during the baseline:
```bash
ROLE="Storage Blob Data Contributor"
API_PID=$(az identity show -g rg-gyazo-dev -n id-gyazo-api-dev --query principalId -o tsv)
# Resolve the scope from the live assignment (no hardcoded IDs). Exactly one line, ending in
# /blobServices/default/containers/images (images_container_id, modules/storage/outputs.tf:26-29):
SCOPE=$(az role assignment list --assignee "$API_PID" --role "$ROLE" --all --query "[].scope" -o tsv)
echo "$SCOPE" | wc -l                                   # must print 1, else stop
az role assignment list --assignee "$API_PID" --role "$ROLE" --all \
  --query "[].{id:id, role:roleDefinitionName, scope:scope}" -o table   # the one row to be deleted
```
The orchestrator reports `API_PID` (an object ID: an identifier, not a secret), the scope and
that row in chat, then gives the owner this command with both values filled in:
```bash
# Owner's terminal, Git Bash. (PowerShell: drop "MSYS_NO_PATHCONV=1" and the backslashes,
# keep the quotes.) Removes only the api identity's Storage Blob Data Contributor assignment
# on the images container; nothing else.
date -u +%Y-%m-%dT%H:%M:%SZ        # T_delete: paste this time back into the chat
MSYS_NO_PATHCONV=1 az role assignment delete \
  --assignee "<API_PID>" \
  --role "Storage Blob Data Contributor" \
  --scope "<SCOPE>"
```
`MSYS_NO_PATHCONV=1` stops Git Bash from rewriting the `/subscriptions/...` scope. The
orchestrator writes the owner's T_delete to `$SCRATCH/$RUN.t_delete` and checks, read-only:
```bash
az role assignment list --assignee "$API_PID" --all \
  --query "[].{role:roleDefinitionName, scope:scope}" -o table   # 5 rows; Blob Delegator still there
```
The activity log (capture script, 5.5) gives the authoritative delete time; use it if the
owner's time differs from it by more than a few seconds.

### 5.3 Watch for the failure and the alerts (read-only)
- Wait (Monitor) until the CSV has an `upload` row with status 500, or 15 min after
  T_delete (then abort, section 6). Record F = that row's `ts`.
- Then poll the alerts query (section 2) once a minute (Monitor until-loop), and record the
  time each of the three alerts is first seen Fired. Also note the time of any action-group
  email.
- Gate for the restore: `EdgeErrorRatioExperiment` Fired **and** the CSV shows every upload
  failing for at least 3 min (the mixed period is over), or 8 min after F, whichever is first.
  If the experiment rule isn't Fired 8 min after F, restore anyway and record H2.6 refuted.

### 5.4 Restore through Terraform (approved: dispatch and plan read by the orchestrator; **the owner approves the gate**)
The restore creates a role assignment, which is IAM and so outside D-038 class 1: the
orchestrator dispatches the run and reads the plan, and the **owner approves the `apply`
environment gate** in GitHub.
```bash
gh workflow run apply.yml --ref main                    # (approved) allow_destroy stays false
RUN_ID=$(gh run list --workflow apply.yml --limit 1 --json databaseId -q '.[0].databaseId')
gh run view "$RUN_ID" --json headSha,status,jobs        # plan job green = destroy guard passed
```
Plan check, before the gate (the run summary isn't readable through the API, per the M4
evidence doc, so read the same plan locally at the run's head SHA; read-only, `-lock=false`):
```bash
git -C <clean checkout> rev-parse HEAD                  # == the run's headSha
terraform -chdir=infra/terraform/envs/dev plan -lock=false -input=false
```
The plan must be exactly: `azurerm_role_assignment.api["blob_contributor"]` will be created
(role Storage Blob Data Contributor, scope the images container, principal the api identity)
and `Plan: 1 to add, 0 to change, 0 to destroy`. If so, the orchestrator reports that resource
address and the plan line in chat and asks the owner to approve the `apply` gate for run
`$RUN_ID` (Actions → the run → Review deployments → apply → Approve). Anything else (another
change, a replace, a failed guard): tell the owner not to approve, cancel the run
(`gh run cancel "$RUN_ID"`), and ask how to proceed.
```bash
gh run watch "$RUN_ID" --exit-status                    # after the owner's approval:
                                                        # "Apply complete! Resources: 1 added, 0 changed, 0 destroyed."
date -u +%Y-%m-%dT%H:%M:%S.%3NZ | tee "$SCRATCH/$RUN.t_restored"              # T_restored
az role assignment list --assignee "$API_PID" --all -o table   # 6 rows again
```
Note the restore makes a **new** assignment (a new GUID), which matches Terraform's state.
Then wait (Monitor) until the CSV shows `upload` rows back at 201 for 5 min in a row (R = the
last 500), or 10 min after T_restored (abort criterion). If the `load-sparse` Job ends before
that, start a second one (approved: load Jobs) for the recovery check.

### 5.5 Scripted evidence capture
Saved as `$SCRATCH/capture-02.sh` and run with the run name after the Job completes, and once
more after the last alert has Resolved (it overwrites with the longer window):
```bash
#!/usr/bin/env bash
# capture-02.sh <RUN>: PromQL over [start, now], events, alerts, App Insights. Read-only.
set -euo pipefail
RUN=$1; D=experiments/02-break-storage/data/$RUN; mkdir -p "$D"
START=$(cat "$SCRATCH/$RUN.start"); START=$((START - 600)); END=$(date -u +%s)
EP=$(MSYS_NO_PATHCONV=1 az resource show -g rg-gyazo-dev -n amw-gyazo-dev \
  --resource-type Microsoft.Monitor/accounts --query properties.metrics.prometheusQueryEndpoint -o tsv)
promq() {  # <name> <PromQL>: range query, 30 s step, raw JSON (labels only, no image IDs)
  MSYS_NO_PATHCONV=1 az rest --method post --url "$EP/api/v1/query_range" \
    --resource https://prometheus.monitor.azure.com \
    --headers Content-Type=application/x-www-form-urlencoded \
    --body "query=$(jq -rn --arg q "$2" '$q|@uri')&start=$START&end=$END&step=30s" > "$D/promql-$1.json"
}
S='envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"'
for w in 2m 5m 30m 1h 6h; do
  promq "edge-ratio-$w" "sum(rate(${S},envoy_response_code_class=\"5\"}[$w])) / sum(rate(${S}}[$w]))"
done
promq edge-by-class "sum by (envoy_response_code_class) (increase(${S}}[1m]))"
promq api-by-route-class 'sum by (route, status_class) (increase(http_requests_total[1m]))'
promq api-5xx-ratio 'sum(rate(http_requests_total{status_class="5xx"}[2m])) / sum(rate(http_requests_total[2m]))'
promq worker-results 'sum by (result) (increase(worker_jobs_total[5m]))'
promq api-restarts 'max(kube_pod_container_status_restarts_total{namespace="gyazo",container="api"})'
promq api-available 'min(kube_deployment_status_replicas_available{namespace="gyazo",deployment="api"})'
kubectl -n gyazo get events --sort-by=.lastTimestamp -o wide > "$D/events-gyazo.txt"
kubectl -n gyazo get pods -l app.kubernetes.io/name=gyazo-api -o jsonpath=\
'{range .items[*]}{.metadata.name} {range .status.conditions[*]}{.type}={.lastTransitionTime} {end}restarts={.status.containerStatuses[0].restartCount}{"\n"}{end}' \
  > "$D/api-pod-conditions.txt"
SUB=$(az account show --query id -o tsv)
MSYS_NO_PATHCONV=1 az rest --method get --url \
  "https://management.azure.com/subscriptions/$SUB/providers/Microsoft.AlertsManagement/alerts?api-version=2023-07-12-preview&timeRange=1d" \
  > "$SCRATCH/$RUN-alerts.json"                       # raw stays outside the repo
jq -r '.value[] | select((.properties.essentials.alertRule // "") | test("prg-gyazo-dev-")) |
  [.name, .properties.essentials.severity, .properties.essentials.monitorCondition,
   .properties.essentials.startDateTime, (.properties.essentials.monitorConditionResolvedDateTime // "")] | @tsv' \
  "$SCRATCH/$RUN-alerts.json" > "$D/alerts.tsv"
MSYS_NO_PATHCONV=1 az monitor activity-log list -g rg-gyazo-dev --offset 3h \
  --query "[?contains(operationName.value, 'roleAssignments')].{op:operationName.value, status:status.value, time:eventTimestamp}" \
  -o tsv > "$D/activity-role-assignments.tsv"
```
Then the two KQL queries from section 2 (save the results as `$D/appinsights-*.json`), the
`load.py` summary lines (`tail -20 "$D/$RUN.csv"`), and a dashboard screenshot of the API
row (Error ratio panel) over the run. The dashboard has no edge-availability panel yet
(`docs/m4-plan.md` item 4 adds it); the edge PromQL above stands in for it.

### 5.6 After the run
1. Let the load Job finish: `kubectl -n gyazo wait --for=condition=Complete "job/$JOB" --timeout=3600s`.
2. Wait (Monitor) for all three alerts to show Resolved (bounds in H2.9), then re-run the
   capture script.
3. `kubectl diff -k deploy/appinsights` (no drift from the experiment); `terraform plan` shows
   no changes (the restored assignment matches state).
4. **Disable the experiment rule (approved):** a PR that sets `experiment_alerts_enabled =
   false` (`infra/terraform/envs/dev/main.tf:106`), through `infra-writer` and a fresh
   reviewer. Read its plan before the merge (`apply.yml` runs on push): exactly 1 in-place
   update to `azurerm_monitor_alert_prometheus_rule_group.this["edge-availability"]`
   (the experiment rule's `enabled` true → false), 0 add, 0 destroy. The gate is approved under
   the owner's approval for this apply (section 7), after the plan is read; report the run ID
   and plan summary. Read the rule group back (`EdgeErrorRatioExperiment` `enabled: False`).
   This step is tracked: experiment 2 is not closed in `results.md` until it is done.
5. Remove the load templates after experiment 3 (`kubectl delete -k deploy/manifests/experiments`,
   ask; experiment 3 reuses them).

## 6. Abort criteria and rollback

Rollback is always "restore the role through Terraform" (section 5.4), then check uploads.
Stop the load (`kubectl -n gyazo delete job "$JOB"`, part of the approved load runs) and
investigate if:
- **The baseline isn't clean** (any failed row or 429 in the first 180 s): stop before the
  delete. Nothing to roll back.
- **No 500 within 15 min of the delete** (10 min documented upper bound + 5 min margin):
  restore anyway (5.4), record H2.1 refuted and the observed behaviour (maybe the assignment
  wasn't the one that granted access: re-check the role list).
- **Anything other than uploads breaks:** any `view` row not 302, the api not Ready, an api
  or worker restart, any worker non-ok result, a Pending pod. Restore at once.
- **The restore plan isn't exactly 1 add / 0 change / 0 destroy:** don't approve; cancel the
  run and ask the owner. The api stays without the role until then (uploads fail in dev only).
- **Uploads still fail 10 min after the restore apply:** check the role list (6 rows?), the
  api logs, the activity log. A `kubectl -n gyazo rollout restart deployment/api` (ask, not
  pre-approved) would clear any client-side state; record it as refuting H2.8.
- **The restore apply fails** (e.g. a provider or permission error): read the error; ci-apply
  created this assignment originally, so a failure is unexpected. Fallback, decided by the
  owner and run **in the owner's terminal** (the orchestrator's session denies it):
  `az role assignment create` with the same role and scope, `--assignee-object-id <API_PID>`
  and `--assignee-principal-type ServicePrincipal`. Terraform then still plans a create (the
  new assignment isn't in state), so it needs a `terraform import` of that assignment ID into
  `module.identity.azurerm_role_assignment.api["blob_contributor"]`: a state change, ask.

Partial outcome is still useful: a run where the alert doesn't fire, or fires late, is a
result. Don't extend the fault to "make it fire" beyond 8 min after F.

## 7. Blast radius, safety, cost and approvals

- **Dev only** (`rg-gyazo-dev`, namespace `gyazo`). No other users; uploads and real image
  views are broken for 10–30 min (views through the redirect, see blind spots).
- **One IAM delete and one IAM create**, both on the api identity's single container-scope
  assignment. The worker, smoke and KEDA identities are untouched. The restore goes through
  the reviewed Terraform code and the CI identity, so state and Azure match afterwards.
- **No data deletion.** Failed uploads write nothing; successful test uploads (up to about 300 small
  PNGs) stay in storage like every other image (retention is an M4 known gap).
- **The key stays in the cluster** (CSI mount in the load pod, as in experiment 1).
- **Cost:** about 1 h of the already-running cluster; a few MB of blob storage; Prometheus
  ingestion of 0.3 req/s is negligible; the experiment rule costs cents per month while
  enabled (Prometheus alert rules are billed per evaluated rule, about $0.0x per month per
  rule at a 1-minute interval). App Insights: a few hundred extra request and dependency rows,
  well under the 0.2 GB/day cap.

### Approvals
The owner approved, in this session on **2026-12-10 UTC** ("Yes, run all three": experiment 2
blob-role removal, the poison message, the load burst), the following steps of this
experiment:
- the `az role assignment delete` of the api's Storage Blob Data Contributor assignment
  (5.2), **run by the owner in their own terminal** with the values the orchestrator
  resolved (the orchestrator's session denies `az role assignment delete/create`);
- its restore through `apply.yml` (5.4): the orchestrator dispatches the workflow and reads
  the plan (exactly 1 add / 0 change / 0 destroy); **the owner approves the `apply` gate**,
  because a role assignment is IAM and outside D-038 class 1;
- the applies that enable (done: PR #55, `12d7fb6`, run 48459558305) and disable (5.6.4) the
  experiment rule;
- starting the cluster for the run (`aks-power`, D-038 class 2 anyway);
- installing the load templates (`kubectl apply -k deploy/manifests/experiments`) (5.0);
- the load Jobs (`load-sparse`, including a second one for the recovery check) and deleting
  them on abort.

Not covered, ask first: anything in section 6 marked "ask", a plan with any other change, an
api restart, `kubectl delete -k` of the templates, and moving the nightly stop.

## 8. What to record

In `results.md` (template in `experiments/README.md`):
- Approvals (quote the owner's words and the time), the commit, the api and smoke image digests,
  the apply run IDs (restore, disable) and their plan summaries.
- Pre-flight output (4.2), including the measured background P_W and the **recomputed predicted
  fire times, written down before the delete**.
- Timeline: job start, T_delete, the first 500 (F), the end of the mixed period, each alert's
  Fired time, the restore dispatch, the gate approval, "Apply complete", T_restored, the first
  201 after it, R, each alert's Resolved time, each email (if any).
- The `load.py` summary lines and the CSV in `data/`, plus the capture-script outputs. Before
  committing anything under `data/`: grep for `X-API-Key`, `sig=` and 22-character
  base62 tokens, and run gitleaks on the staged diff. The api log in `$SCRATCH` never goes in
  the repo (it has image IDs).
- Verdict per hypothesis ID, lessons, follow-ups (owner and trigger), the `docs/spec.md`
  "Milestone status" update (A4), and the experiments index.
- Follow-ups to consider: a probe that follows the redirect (the blind spot in section 3),
  and whether the 14.4× rule needs a minimum-traffic guard (it pages on a handful of requests).
