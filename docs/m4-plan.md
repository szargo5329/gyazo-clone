# M4 plan — queue autoscaling, traces, SLO alerts, experiments 2–3

Status: accepted plan (2026-12-06). The stack choices are in D-039. The node resize this milestone needed is done (D-037).

## Goal (from `docs/spec.md`)
"Queue + KEDA worker, OTel traces, SLO + alerts; experiments 2–3." Verification: "Trace spans API→queue→worker; burn-rate alert fires in experiment."

## Acceptance criteria → evidence (planned up front, retro rule P9)

| # | Criterion (as written) | End-to-end evidence that tests it |
|---|---|---|
| A1 | The worker scales on queue length | Experiment 3: an open-loop burst of uploads through the public LB. Capture the ScaledObject/HPA events, the worker replica count over time (kube-state-metrics in the dashboard) and the queue depth panel. Replicas go from min to >1 and back after the queue drains. |
| A2 | Trace spans API → queue → worker | One real upload from ShareX (or the load Job) through the public URL. App Insights transaction view shows one operation ID with spans for `POST /upload`, the blob write, the queue send and the worker's process span, linked via `traceparent` in the message body. Screenshot plus the operation ID. |
| A3 | An SLO with alerts | The SLO is defined in `observability/slo.md`: availability of `/upload` + `/i/<id>` at the edge (Envoy), 99.5% over 30 days. Prometheus rule groups in Terraform with multi-window burn-rate rules (14.4× over 1h/5m, 6× over 6h/30m), plus a short-window "experiment" rule. |
| A4 | The burn-rate alert fires in an experiment | Experiment 2 (break storage access): the alert goes Fired, then Resolved, in Azure Monitor and the email arrives. Scripted capture per `experiments/README.md` (gate on the last event). |
| A5 | Experiments 2–3 written up | `experiments/02-*/` and `experiments/03-*/`, each with hypothesis, method, dashboards, recovery and lessons, using the experiment 1 format. |
| A6 | A stuck-job alert (M3 gap) | An alert on queue message age or poison count. In experiment 3, or with a deliberately poisoned message: the alert fires. |

## Work items (in order)

1. **kubectl access:** works again (2026-12-06). The owner's public IP is back on the API server allowlist. If it changes again, updating the allowlist is a security-posture change, so it's asked (D-038).
2. **KEDA add-on + ScaledObject**
   - Terraform: `workload_autoscaler_profile { keda_enabled = true }`. Additive, so pre-approved under D-038.
   - Measure real KEDA requests with `kubectl describe node`, which closes the D-037 gap.
   - **IAM (owner):** a federated credential for `kube-system:keda-operator` on a dedicated UAMI, and Storage Queue Data Reader for that UAMI on the queue (or storage account, if queue scope isn't supported).
   - Manifests (infra-writer): `TriggerAuthentication` (azure-workload) and a `ScaledObject` on the worker (azure-queue scaler, `minReplicaCount` 1, `maxReplicaCount` 3, the abuse cap from spec).
3. **Traces**
   - Terraform: a workspace-based Application Insights resource with local auth disabled (Entra only) and a daily cap. **New resource (owner):** ingestion is free up to 5 GB/month, but it's a new billable resource, so it's asked.
   - **IAM (owner):** Monitoring Metrics Publisher for the api and worker UAMIs on the App Insights resource.
   - App: `azure-monitor-opentelemetry` in api and worker with Entra auth and sampling. The api injects `traceparent` into the queue message body; the worker extracts it and starts a linked span. Needs unit tests, `/security-review`, and a check that no secrets or `/i/<id>` URLs get into span attributes.
4. **SLO + alerts**
   - Envoy PodMonitor (port 19001, `/stats/prometheus`, keep-allowlist relabel) for the edge SLI.
   - `observability/slo.md`.
   - Terraform `azurerm_monitor_alert_prometheus_rule_group`: burn-rate rules, the stuck-job rule (queue age / poison), and an email action group. **New billable rules (owner):** cents per month, asked once for the whole set.
5. **Experiment 2 — break storage access:** remove the worker's (or api's) storage role assignment, watch the alert, then restore by re-applying Terraform. **IAM delete + recreate (owner).** RBAC propagation can take up to 10 min, which the plan accounts for.
6. **Experiment 3 — saturate the queue:** load Job burst. KEDA scales the worker; A1 and A6 evidence.
7. **Close-out:** milestone status with an evidence list and a known-gaps table, the retro, the tutor's `docs/learning/m4.md`, and auditor sign-off.

## Owner approvals this milestone needs (batched where possible)
1. IAM batch: KEDA UAMI + federated credential + Storage Queue Data Reader (queue scope); a bootstrap change adding Monitoring Metrics Publisher to the ci-apply ABAC allowlist; Monitoring Metrics Publisher for api/worker on App Insights.
2. New billable resources batch: Log Analytics workspace + App Insights (0.2 GB/day cap) and the alert rule groups + action group (see D-039 cost).
3. Experiment 2: delete and recreate one role assignment.

Everything else (qualifying applies, cluster start/stop, deploys of reviewed manifests, merges after review and audit) proceeds under D-038.

## Re-targeted from M4 (not done here, with reasons)
Speed: the owner wants M4 → M-AI → demo → teardown. The M3 "M4 threat review" rows (egress FQDN policy, default-deny in edge namespaces, XFF trust range, chart digest pins, the negative NetworkPolicy test, the Key Vault role drift, the second lock file) are re-targeted to **M9 known gaps** (documented, not fixed), except two that M-AI depends on:
- **Image retention / janitor:** needed before M-AI stores overviews. Done in M-AI.
- **Upload atomicity (orphan blobs):** cheap to fix next to the queue work. Done here only if time allows, otherwise it goes to M9.
The close-out table will list each row with its new trigger and reason (retro rule: never silently carried).
