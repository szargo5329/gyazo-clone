# M4 observability infra: apply and deploy (2026-12-09/10 UTC)

PRs #46 (tracing), #47 (infra), #49 (image pin + KEDA identity). Decisions D-039, D-040.
All items are **verified** with the command output named, unless marked otherwise.

## Authority
- IAM and billable resources: owner batch approval in session 2026-12-06 ("Yes, both batches", D-039). The applies below are **not** D-038 class 1, because they contain IAM and new paid resources.
- Resource provider registration: owner approval in session 2026-12-09 ("Yes, register both").
- Envoy PodMonitor: owner approval in session 2026-12-09 ("Yes, deploy it").
- `deploy/appinsights` apply: D-038 class 3. The KEDA TriggerAuthentication/ScaledObject and the keda-operator SA annotation: the owner's IAM batch.

## Sequence
1. **Bootstrap (local apply).** The plan showed 1 in-place change to `azurerm_role_assignment.ci_apply_rbac_admin`, adding only `3913510d-42f4-4e42-8a64-420c390055eb` (Monitoring Metrics Publisher) to both the `@Request` and `@Resource` GUID lists, with 0 destroys. Applied from the saved plan: "Apply complete! Resources: 0 added, 1 changed, 0 destroyed."
2. **Merge #47 → apply run 48447817804 (push, 1eeb3d2): failed partway.**
   - Plan: 10 add / 0 change / 0 destroy (local read-only plan at the merged SHA; the run summary isn't readable through the API). The gate was approved on that plan.
   - Created: action group, KEDA UAMI, KEDA federated credential, KEDA queue-reader role.
   - Failed: `409 MissingSubscriptionRegistration` for `Microsoft.OperationalInsights` (the workspace) and `Microsoft.AlertsManagement` (both rule groups). App Insights and the two publisher roles depend on the workspace, so they weren't attempted.
   - Cause: azurerm 5.x doesn't register providers, and ci-apply can't (D-021). The M4 plan didn't check provider registration for the new resource types (retro item).
3. **Providers registered** (owner-approved): `az provider register` for both. Both report `Registered`.
4. **Apply run 48448982442 (workflow_dispatch, b924f10): success**, 01:30:39 → 01:33:29 UTC. Plan: 6 add / 0 change / 0 destroy (local read-only plan at b924f10: two publisher role assignments, App Insights, the workspace, two rule groups). "Apply complete! Resources: 6 added, 0 changed, 0 destroyed."
5. **KEDA operator identity.** `kubectl annotate serviceaccount keda-operator -n kube-system azure.workload.identity/client-id=5cd42ee7-…` plus a rollout restart. Both new pods have `AZURE_CLIENT_ID` and `AZURE_FEDERATED_TOKEN_FILE` injected.
6. **Deploy from a clean checkout of origin/main at 1c0fc78** (`git status` clean, HEAD == origin/main):
   - `kubectl diff -k deploy/appinsights`: 3 objects. The api and worker image digests change to the #46 build (run 48448931052) and gain `envFrom`; ConfigMap `appinsights-87d5mch62k` is created with `APPLICATIONINSIGHTS_CONNECTION_STRING` (instrumentation key masked here; it's an identifier with local auth off), `OTEL_TRACES_SAMPLER=parentbased_always_on` and `APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL=true`. Nothing on the ask list. Applied; both rollouts completed.
   - `kubectl apply -k deploy/manifests/keda`: ScaledObject `worker` (1..3, queueLength 5) and TriggerAuthentication `worker-queue` (azure-workload, the KEDA identity).
   - `kubectl apply -k deploy/manifests/monitoring`: PodMonitor `envoy-public` created; api and worker unchanged.
   - Node headroom before the deploy (`kubectl describe node`): 2212m of 3860m CPU requested (57%).

## Results
| Check | Result |
|---|---|
| KEDA auth to the queue | HPA `keda-hpa-worker` shows `0/5 (avg)`; ScaledObject `Ready=True`, `Active=False` (empty queue); no auth errors in the keda-operator logs; worker stays at 1 replica |
| Traces exported over Entra | Worker log: `tracing enabled (service.name=gyazo-worker)`. App Insights `AppRequests` (Log Analytics query API) shows `gyazo-api GET / 200` and `gyazo-api GET /i/{image_id} 404` from two public requests |
| Redaction on live data | The stored `Url` for the 404 is `https://…/i/{id}`, `ClientIP` is `0.0.0.0`, and `Properties` holds only `_MS.*` keys: no header, query or image ID |
| Envoy SLI series | `count by (envoy_response_code_class) (envoy_http_downstream_rq_xx)` returns 5 series (classes 1–5) for one proxy pod, as the keep-list predicted |
| SLI expression | Request rate on `https-10443` ≈ 0.06 req/s; 5xx ratio 0 |
| Rule groups | `prg-gyazo-dev-edge-availability`, `prg-gyazo-dev-worker` exist |

## A2: end-to-end upload trace (verified 2026-12-10 UTC)
The owner uploaded one screenshot through ShareX with the owner key at 02:07:15Z. The worker logged `processed id=<ID> 255x250` at 02:07:17Z. One operation in App Insights holds all 9 spans, and each span's `ParentId` is the `Id` of the span named in the Parent column:

| Time (UTC) | Role | Span | Parent | ms |
|---|---|---|---|---|
| 02:07:15.743 | gyazo-api | `POST /upload` (request) | caller | 159 |
| 02:07:15.745 | gyazo-api | `blob.upload` | `POST /upload` | 82 |
| 02:07:15.828 | gyazo-api | `table.insert` | `POST /upload` | 14 |
| 02:07:15.842 | gyazo-api | `queue.publish` (producer) | `POST /upload` | 59 |
| 02:07:17.778 | gyazo-worker | `queue.process` (consumer) | **`queue.publish`** | 145 |
| 02:07:17.778 | gyazo-worker | `blob.download` | `queue.process` | 33 |
| 02:07:17.849 | gyazo-worker | `blob.upload` | `queue.process` | 11 |
| 02:07:17.860 | gyazo-worker | `table.update` | `queue.process` | 56 |
| 02:07:17.916 | gyazo-worker | `queue.delete` | `queue.process` | 6 |

The `queue.process` → `queue.publish` parent link shows that the traceparent carried in the message body (D-040) crosses the queue. All spans have `Success=true`. Queue wait was about 1.9 s (measured). That it's mostly the worker's poll interval is an inference.

**Redaction on the trace:** a full-column search (`where * has "<ID>"`) over `AppRequests` and `AppDependencies` returns 0 rows. Span names, URLs and properties carry no image ID.

**Finding: app log lines were exported (fixed).** The same search over `AppTraces` returned 2 rows: the api's `uploaded id=<ID> …` and the worker's `processed id=<ID> …`.
- **Cause:** azure-monitor-opentelemetry 1.8.12 ignores the `disable_logging` / `disable_metrics` arguments and reads `OTEL_LOGS_EXPORTER` / `OTEL_METRICS_EXPORTER` instead (D-040 correction).
- **Exposure:** 6 AppTraces rows from the first deploy (01:41Z) to the fix, 2 of them with an image ID. A 7th, `shutdown requested`, came from the old pod during the rollout. They are readable only by the owner, with 30-day retention.
- **Fix:** PR #52 (overlay env, merged 73b34d1) was deployed under D-038 class 3 from a clean checkout at 73b34d1.
  - `kubectl diff`: new ConfigMap `appinsights-97kb9mhgh8` plus the envFrom rename on api and worker, nothing else.
  - Rollout at 02:17:24Z; both pods show `OTEL_LOGS_EXPORTER=none` and `OTEL_METRICS_EXPORTER=none`.
  - PR #51 adds the code guard and a test that runs the distro's real configuration step.
- **Verified after the overlay rollout (startup path):** 6 new `AppRequests` rows (ingestion working), and the only `AppTraces` row is the *old* worker pod's `shutdown requested` at 02:17:25Z, sent while it terminated. The new pods' startup lines (`tracing enabled …`, `metrics server listening …`), which reached `AppTraces` from both api and worker on the previous deploy (rows at 01:41:33–35Z, gyazo-worker and gyazo-api `tracing enabled …`), did not arrive.
- **Verified on the upload path (after the code guard shipped):** PR #54 pinned the #51 images (build run 48455713587). It was deployed under D-038 class 3 from a clean checkout at a4bd287; `kubectl diff` showed only the two image digests. Pods started at 02:30:29Z.
  - The owner uploaded a second screenshot at 02:39:51Z and opened its link. The worker processed it (`327x270`) at 02:39:52Z.
  - App Insights holds one 9-span trace for it (the same api → queue → worker chain as above).
  - `AppTraces` since 02:30Z: **0 rows**.
  - The full-column search for the new ID over `AppRequests`, `AppDependencies`, `AppExceptions` and `AppTraces` since 02:30Z: **0 rows**. The view is in that window: `AppRequests` has `GET /i/{image_id}` → 302 at 02:40:26Z, with `Url` stored as `…/i/{id}`. (The redaction would also make an un-ingested view return 0 rows; the stored row is what proves the view was covered.)
- **Owner decision (2026-12-10 UTC): leave the 2 rows.** They're readable only by the owner and hold one ID from the owner's own test upload. They go at teardown or with 30-day retention. A purge would need the Data Purger role (IAM), is irreversible, and runs asynchronously.

### Queries used
Log Analytics query API (no CLI extension needed); `WS` is `az monitor log-analytics workspace show -g rg-gyazo-dev -n log-gyazo-dev --query customerId -o tsv`:
```bash
MSYS_NO_PATHCONV=1 az rest --method post --url "https://api.loganalytics.io/v1/workspaces/$WS/query"   --resource https://api.loganalytics.io --body '{"query": "<KQL>"}'
```
- Inventory: `union AppRequests, AppDependencies | where TimeGenerated > ago(40m) | summarize n=count(), latest=max(TimeGenerated) by AppRoleName, Type, Name`. Avoid reserved words such as `last` and `first` as column names.
- One trace: `let op = toscalar(AppRequests | where Name == "POST /upload" | top 1 by TimeGenerated desc | project OperationId); union AppRequests, AppDependencies | where OperationId == op | project TimeGenerated, AppRoleName, Name, Id, ParentId, DurationMs, Success | order by TimeGenerated asc`
- Leak search: `union withsource=T AppRequests, AppDependencies, AppExceptions, AppTraces | where TimeGenerated > ago(40m) | where * has "<ID>" | project T, coalesce(Name, Message)`

Managed Prometheus: the endpoint is `MSYS_NO_PATHCONV=1 az resource show -g rg-gyazo-dev -n amw-gyazo-dev --resource-type Microsoft.Monitor/accounts --query properties.metrics.prometheusQueryEndpoint -o tsv`. Query it with `az rest --method post --url "$EP/api/v1/query" --resource https://prometheus.monitor.azure.com --headers Content-Type=application/x-www-form-urlencoded --body "query=<PromQL>"`.

## Not yet verified
- **Alert firing and email delivery (A4, A6)**: the experiments, plus the owner adding an email to `ag-gyazo-dev` in the portal. **Untested.**
- **KEDA scaling under load (A1)**: experiment 3. **Untested.**
