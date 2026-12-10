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

## Not yet verified
- **A2 end-to-end trace (api → queue → worker)**: needs an upload with the owner key (owner action). **Untested.**
- **Alert firing and email delivery (A4, A6)**: the experiments, plus the owner adding an email to `ag-gyazo-dev` in the portal. **Untested.**
- **KEDA scaling under load (A1)**: experiment 3. **Untested.**
- **The api's "tracing enabled" log line**: the api's INFO logs are below uvicorn's default level, so the App Insights rows above are the proof instead.
