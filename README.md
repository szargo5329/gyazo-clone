# gyazo-clone: a platform-engineering project on Azure

> **Skeleton.** This README is finished at M9: the demo, the teardown steps and the final
> cost numbers go in then. Every claim below links to the file it comes from.

## What and why

A Gyazo-style screenshot host: upload an image (web UI or ShareX), get an unguessable short
link, open it. After upload, a worker makes a thumbnail and asks a vision model for a short
overview of the screenshot. The app is deliberately thin. **The point is the platform around
it and running the AI step like a production dependency:** Terraform-built Azure
infrastructure, keyless identity everywhere (workload identity, GitHub OIDC), an SLO with
burn-rate alerts, written-up failure experiments, and a model call with evals, privacy,
cost and failure-handling decisions. Scope and goals: [`docs/spec.md`](docs/spec.md).
Every non-trivial choice, with alternatives: [`docs/decisions.md`](docs/decisions.md).

## Architecture

- A client (web UI or ShareX) calls `POST /upload` with the owner key. Envoy Gateway enforces
  a body cap and a per-IP rate limit on `/upload`, then routes to the api ([D-028](docs/decisions.md)).
- The api writes the image to Blob Storage, a record to Table Storage and a job to a Storage
  Queue ([D-003](docs/decisions.md)). `GET /i/<id>` redirects (302) to a short-lived
  user-delegation SAS URL, so image bytes never pass through the api ([D-004](docs/decisions.md)).
- A queue worker, scaled by the KEDA add-on (1 to 3 replicas), makes the thumbnail, then asks
  Azure OpenAI (gpt-4.1-mini, Entra-only, no keys) for the overview as a separate step with
  its own status ([D-039](docs/decisions.md), [D-043](docs/decisions.md)).
- Metrics go to Azure Managed Prometheus with Azure Monitor dashboards with Grafana
  ([D-031](docs/decisions.md)); traces go to Application Insights over Entra
  ([D-039](docs/decisions.md), [D-040](docs/decisions.md)).
- GitHub Actions authenticates with OIDC and runs Terraform plan and apply, with an approval
  gate and a destroy/replace guard ([D-012](docs/decisions.md), [D-016](docs/decisions.md)).

```mermaid
flowchart LR
  client["Web UI / ShareX"] -->|"HTTPS POST /upload, GET /i/id"| edge["Envoy Gateway<br/>(rate limit, body cap, TLS)"]
  edge --> api["api (FastAPI)"]
  api --> blob[("Blob Storage")]
  api --> table[("Table Storage")]
  api --> queue[("Storage Queue")]
  queue --> worker["worker<br/>(KEDA, 1-3 replicas)"]
  worker --> blob
  worker --> table
  worker -->|"Entra token"| aoai["Azure OpenAI<br/>gpt-4.1-mini"]
  api -. metrics .-> prom["Managed Prometheus<br/>+ Grafana dashboards"]
  worker -. metrics .-> prom
  edge -. SLI .-> prom
  api -. traces .-> ai["Application Insights"]
  worker -. traces .-> ai
  gha["GitHub Actions"] -->|"OIDC"| tf["Terraform"]
  tf --> azure["Azure resources"]
```

## Results worth reading

| Result | Key finding |
|---|---|
| [Experiment 1: kill the api pod](experiments/01-kill-pod/results.md) | Clients saw 503s for about 2.5 s while the api's own metrics showed zero 5xx, so the availability SLO is now measured at Envoy, not in the api. |
| [Experiment 2: break storage access](experiments/02-break-storage/results.md) | Removing the api's blob role failed every upload with 500 while views kept working (the view path signs links with a cached key). The **ticket** burn-rate alert fired; the **page** alert did not, because 29.5 min of healthy traffic diluted its 1-hour window. That is the intended multi-window trade-off. It also found an Envoy-to-uvicorn keep-alive race (pre-fault 503s). |
| [Experiment 3: saturate the queue](experiments/03-saturate-queue/results.md) | After an experiment pause to 0, KEDA scaled the worker 0 → 1 → 2 on an 8-job backlog, but the second pod arrived after the work was done. A poison message failed 4 times, was dropped on its 5th delivery, and raised `WorkerStuckJob`. The run also exposed an orchestrator script bug that left the worker paused for 10 h 45 min. |
| [CI IAM guardrail test](docs/spec.md) (M1 known gaps, ABAC negative test) | Acting as the CI apply identity ([`abac-check.yml`](.github/workflows/abac-check.yml), run 45751807956): a self-grant and a non-allowlisted role were both denied by the ABAC condition, and an allowlisted grant to a workload identity succeeded. |
| [SLO and runbook](observability/slo.md) | 99.5 % of edge requests over 30 days, multi-window burn-rate alerts, rules tested with `promtool` in CI. |

[Experiment 5](experiments/05-model-down/results.md) (model endpoint down) ran in M-AI: uploads and links kept working, only the descriptions were missing (fast failure only; a slow or hanging model is untested).
[Experiment 4](experiments/04-bad-deploy/results.md) (bad deploy and rollback) ran in M6: a version with a missing image never got traffic, and `git revert` was live 5 min 23 s after its merge, most of it spent waiting for Argo CD's sync timeout.

## Tech stack

| Area | Choice | Decision |
|---|---|---|
| Cloud and region | Azure, centralus | D-013 |
| Infrastructure as code | Terraform (azurerm 5.x), remote state in Azure Storage | D-006 |
| Cluster | AKS 1.36, Free tier, one Standard_D4s_v6 node, Azure CNI overlay with Cilium | D-021, D-037 |
| Edge | Gateway API with Envoy Gateway v1.10.0, cert-manager v1.21.3, Let's Encrypt | D-008, D-011, D-028 |
| App | FastAPI api, React (Vite) web UI, Python queue worker | D-002 |
| Data and jobs | Blob, Table and Queue Storage | D-003 |
| Scaling | KEDA AKS add-on on queue length | D-039 |
| Identity and secrets | Workload identity for pods, GitHub OIDC for CI, Key Vault via the Secrets Store CSI driver | D-005, D-012, D-027 |
| Observability | Managed Prometheus, Azure Monitor dashboards with Grafana, App Insights (OpenTelemetry), Prometheus burn-rate alerts | D-031, D-039, D-040 |
| AI | Azure OpenAI gpt-4.1-mini (GlobalStandard), Entra-only | D-043 |
| Deployment | Helm chart (`deploy/helm`) | D-049 |
| Delivery | ArgoCD syncs the Helm chart from `main` (M6) | D-050 |
| Planned | Ansible-configured self-hosted runner (M8) | D-042, D-044 |

## Cost notes

- Budget: $50/month with a spend alert, created by hand in the portal ([D-017](docs/decisions.md)).
  A budget only alerts; it never stops spending.
- The cluster is stopped when not in use (`az aks stop`, run by hand at the end of each working session; the nightly stop workflow is best-effort and often runs hours late;
  [`docs/spec.md`](docs/spec.md) "Cost control", [D-025](docs/decisions.md)). Stopping saves
  node compute only; the load balancer, public IPs, disks, ACR and storage keep billing.
- The node is Standard_D4s_v6 at $0.228/h (retail price, [D-037](docs/decisions.md)).
- AI overview: about $0.002 per image (researcher estimate, [D-043](docs/decisions.md)),
  with a $2 operating budget for M-AI that is watched, not enforced in code
  ([`docs/m-ai-plan.md`](docs/m-ai-plan.md), known gaps).
- Everything is torn down after the demo (success criterion 7). *M9: actual spend from Cost
  Management goes here.*

## Status

Target: all required milestones, including the demo and verified teardown, by 2026-12-21
([`docs/spec.md`](docs/spec.md) "Schedule").

| Milestone | Scope | Status |
|---|---|---|
| M0 | Workflow: agents, hooks, CI skeleton | Done 2026-11-16 |
| M1 | Azure foundation, GitHub OIDC, budget alert | Done with gaps 2026-11-21 |
| M2 | Local app: api, web, worker, tests | Done 2026-11-23 |
| M3 | First vertical slice on AKS, metrics, experiment 1 | Done with gaps 2026-12-05 |
| M4 | Queue + KEDA worker, traces, SLO + alerts, experiments 2–3 | Done with gaps 2026-12-12 |
| M-AI | AI screenshot overview, evals in CI, experiment 5 | In progress ([plan](docs/m-ai-plan.md)) |
| M5 | Helm chart replaces the raw manifests | In progress: chart live 2026-12-17, deploys and rollbacks go through Argo CD; sign-off open |
| M6 | ArgoCD GitOps, experiment 4 | In progress: ArgoCD live 2026-12-17, experiment 4 done except self-heal |
| M7 | Loki logs | Dropped (D-042) |
| M8 | Ansible-configured self-hosted runner VM | Pending |
| M9 | README, write-ups, demo, teardown | Pending |

Evidence and known gaps per milestone: [`docs/spec.md`](docs/spec.md) "Milestone status".

## Known gaps worth stating

- Upload is three non-atomic writes (blob, table row, queue message). A failure between
  them can leave an orphan blob or a record stuck at `pending`; no outbox is built. *M9:
  describe how it would be detected and reconciled (a sweep for rows pending longer than
  N minutes).* See [`docs/m-ai-plan.md`](docs/m-ai-plan.md).

## Repo layout

```
app/api/          FastAPI service (+ built React static files)
app/web/          React (Vite) frontend
app/worker/       queue worker (thumbnail, metadata, AI overview)
infra/bootstrap/  one-time Terraform state backend and CI identities
infra/terraform/  main Terraform (modules/ + envs/dev)
deploy/           Helm chart for the app, edge install, ArgoCD setup, older raw manifests
observability/    dashboards, alert rules, SLO definition
experiments/      failure experiments: plan + results per experiment
docs/             spec, decisions, runbooks, evidence, retros, explainers
```

## Teardown and demo

*To be written at M9:* the teardown steps (including the order from D-043 for the AI
account), the verification that no billable resources remain, and the demo.
