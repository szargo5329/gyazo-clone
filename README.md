# Snaps: a platform-engineering project on Azure

**Snaps** is a screenshot tool that uploads to Azure and uses AI to explain what's in your
screenshots. The repo and the Azure resources keep the project's working name, `gyazo-clone`.

![The Snaps web app: an uploaded photo of the Dome of the Rock with an AI-generated description beside it, and buttons to copy the link, open the image or delete it](docs/images/snaps-app.png)

> Built 2026-11-16 to 2026-12-19, milestone by milestone; most claims link to their
> evidence. **The live site is usually off** (the cluster runs only while being worked on); it will be torn down
> after the write-ups. Evidence is labelled **verified** (a CI run, command output), **design-verified**
> (read from code or docs) or **untested**; the labels are in [`docs/spec.md`](docs/spec.md)
> "Milestone status".

## What and why

A Gyazo-style screenshot host: upload an image (web UI or ShareX), get an unguessable short
link, open it. After upload, a worker makes a thumbnail and asks a vision model for a short
overview of the screenshot. The app is deliberately thin. **The point is the platform around
it and running the AI step like a production dependency:** Terraform-built Azure
infrastructure, keyless identity everywhere (workload identity, GitHub OIDC), an SLO with
burn-rate alerts, written-up failure experiments, and a model call with evals, privacy,
cost and failure-handling decisions. Scope and goals: [`docs/spec.md`](docs/spec.md).
Every non-trivial choice, with alternatives: [`docs/decisions.md`](docs/decisions.md)
(D-0xx numbers below point there).

**Highlights**

- **Five failure experiments**, each with a hypothesis, scripted evidence and lessons; two
  of them changed the design (the SLO moved to the edge; a missing-image check was added to CI).
- **The AI step has evals that gate CI:** a deliberately bad prompt scored 1 of 30 and its PR
  was blocked; an early prompt that repeated secrets from screenshots was caught the same way.
- **GitOps with rollback by `git revert`:** a bad version never got traffic, and the revert was
  live 5 min 23 s after its merge with 927 of 927 requests answered.
- **No long-lived secrets:** pods, CI and the AI call all use Entra identities (workload
  identity, GitHub OIDC); the AI account has keys switched off.

## Architecture

- A client (the web UI, or ShareX, a desktop screenshot tool) calls `POST /upload` with the owner key. Envoy Gateway enforces
  a body cap and a per-IP rate limit on `/upload`, then routes to the api ([D-028](docs/decisions.md)).
- The api writes the image to Blob Storage, a record to Table Storage and a job to a Storage
  Queue ([D-003](docs/decisions.md)). `GET /i/<id>` redirects (302) to a short-lived
  signed link (a user-delegation SAS URL), so image bytes never pass through the api ([D-004](docs/decisions.md)).
- A queue worker, scaled on queue length by the KEDA add-on (1 to 3 replicas), makes the thumbnail, then asks
  Azure OpenAI (gpt-4.1-mini, Entra-only, no keys) for the overview as a separate step with
  its own status ([D-039](docs/decisions.md), [D-043](docs/decisions.md)).
- Metrics go to Azure Managed Prometheus with Azure Monitor dashboards with Grafana
  ([D-031](docs/decisions.md)); traces go to Application Insights over Entra
  ([D-039](docs/decisions.md), [D-040](docs/decisions.md)).
- GitHub Actions authenticates with OIDC and runs Terraform plan and apply, with an approval
  gate and a destroy/replace guard ([D-012](docs/decisions.md), [D-016](docs/decisions.md)).
- Argo CD watches the Helm chart on `main` and deploys every merge; a bad deploy is undone
  with `git revert` ([D-049](docs/decisions.md), [D-050](docs/decisions.md)).
- An Azure Logic App stops the cluster every night at 06:17 UTC, with an identity that can
  only read and stop it ([D-052](docs/decisions.md)).
- A small VM, configured by Ansible, runs one GitHub Actions job at a time as a locked-down
  self-hosted runner (M8; [D-044](docs/decisions.md), [D-055](docs/decisions.md)).

![Runtime architecture: clients through Envoy Gateway to the api and KEDA-scaled worker on AKS, Azure Storage, Azure OpenAI, Key Vault and the managed identities](docs/diagrams/runtime.png)

![Delivery and observability: PR checks, Terraform with GitHub OIDC, image build, digest PRs synced by Argo CD, and Managed Prometheus, an Azure Monitor dashboard with Grafana, alert rules and Application Insights](docs/diagrams/delivery.png)

Editable sources: [`runtime.drawio`](docs/diagrams/runtime.drawio), [`delivery.drawio`](docs/diagrams/delivery.drawio) (open in draw.io or diagrams.net).

## Results worth reading

| Result | Key finding |
|---|---|
| [Experiment 1: kill the api pod](experiments/01-kill-pod/results.md) | Clients saw 503s for about 2.5 s while the api's own metrics showed zero 5xx, so the availability SLO is now measured at Envoy, not in the api. |
| [Experiment 2: break storage access](experiments/02-break-storage/results.md) | Removing the api's blob role failed every upload with 500 while views kept working (the view path signs links with a cached key). The **ticket** burn-rate alert fired; the **page** alert did not, because 29.5 min of healthy traffic diluted its 1-hour window. That is the intended multi-window trade-off. It also found an Envoy-to-uvicorn keep-alive race (pre-fault 503s). |
| [Experiment 3: saturate the queue](experiments/03-saturate-queue/results.md) | After an experiment pause to 0, KEDA scaled the worker 0 → 1 → 2 on an 8-job backlog, but the second pod arrived after the work was done. A poison message failed 4 times, was dropped on its 5th delivery, and raised `WorkerStuckJob`. The run also exposed an orchestrator script bug that left the worker paused for 10 h 45 min. |
| [CI IAM guardrail test](docs/spec.md) (M1 known gaps, ABAC negative test) | Acting as the CI apply identity ([`abac-check.yml`](.github/workflows/abac-check.yml), run 45751807956): a self-grant and a non-allowlisted role were both denied by the ABAC condition, and an allowlisted grant to a workload identity succeeded. |
| [SLO and runbook](observability/slo.md) | 99.5 % of edge requests over 30 days, multi-window burn-rate alerts, rules tested with `promtool` in CI. |
| [Experiment 4: bad deploy and rollback](experiments/04-bad-deploy/results.md) | Argo CD deployed three merges by itself. A version with an image that doesn't exist never got traffic, and its `git revert` was live 5 min 23 s after the merge, most of it Argo CD's sync timeout. 927 of 927 page requests returned 200. A missing image passed every required check, so a CI check for it was added ([D-051](docs/decisions.md)). |
| [Experiment 5: model endpoint down](experiments/05-model-down/results.md) | With the model unreachable for 8 min, 24 of 24 uploads, 226 of 226 views and 24 of 24 image pages worked; only the descriptions were missing. Nothing alerted, so an alert was added ([D-054](docs/decisions.md)). A slow or hanging model is untested. |
| [Self-hosted runner guard (M8)](docs/spec.md) | A throwaway PR that tried to run a `pull_request` job on the VM turned the required check red (run 50441956061); a run from a non-`main` branch was skipped; the real job showed a runner user with no extra groups, no sudo and no access to the metadata service (run 50427695586). |

## The AI step, run like a production dependency

The worker asks gpt-4.1-mini for a short description of each screenshot. What makes it more
than an API call ([D-043](docs/decisions.md), [D-046](docs/decisions.md),
[explainer](docs/learning/m-ai.md)):

- **Evals gate CI.** A 30-case suite (`evals/`) runs on PRs that change the prompt, model or
  worker AI code and is a required check. Prompt v3 scores 26 of 30 (86.7 %) against an 80 %
  bar, at $0.00082 per image and 1.7 s mean latency. Prompts 1 and 2 failed it, which is how
  a prompt that repeated secrets from screenshots was caught. A deliberately bad prompt (PR #79)
  scored 1 of 30 and was blocked.
- **Privacy decided before the first call.** No keys (Entra only, `disableLocalAuth: true`), a
  step that strips secret-looking text, and output rendered as text, never HTML.
- **Cost watched.** Token and cost counters in Prometheus; $0.53 actual spend for the AI
  model through 2026-12-18 (Cost Management) against a $2 budget.
- **Failure handled.** A failed description never blocks the upload or the thumbnail
  (experiment 5); failures are retried twice and raise an alert.

## Cost notes

Actual spend from Cost Management, 2026-11-16 to 2026-12-18: **about $56**. Virtual machines are
$43 of it (almost all the AKS node); public IPs $5.50, the container registry $4.50, Azure Monitor $2, the AI model
$0.53, everything else under $1.

What it costs in each state (estimates from retail prices and the daily Cost Management lines,
centralus; the switched-off figure is not a measured month):

| State | Rough cost | What bills |
|---|---|---|
| Everything switched off (cluster stopped, runner VM deallocated) | about $0.65 a day, **~$20 a month** | 3 public IPs (~$11), container registry Basic (~$5), runner disk (~$2.50), the stopped cluster's disks, Azure Monitor and storage (a few dollars) |
| Cluster running | + $0.23 an hour (~$5.50 a day) | the Standard_D4s_v6 node |
| Runner VM running a job | + $0.08 an hour | the Standard_D2als_v7 VM |
| AI descriptions | ~$0.0008 per new image | gpt-4.1-mini tokens; a re-upload of the same bytes is free (cache) |
| Torn down | $0 expected | nothing (see below; not yet done) |

- The Logic App stops the cluster at 06:17 UTC every night (first scheduled run seen on
  2026-12-19), so a forgotten cluster costs at most one day ([D-052](docs/decisions.md)). The runner VM shuts down at 03:00 UTC.
- The $50 budget only alerts; it never stops spending ([D-017](docs/decisions.md)).
- The plan is to keep it only for the write-ups, then tear it down (success criterion 7 in
  [`docs/spec.md`](docs/spec.md)).

## Status

Every milestone is built and signed off except M9 (this README and the teardown), which is
in progress. Success criteria: [`docs/spec.md`](docs/spec.md) "Success criteria".

| Milestone | Scope | Status |
|---|---|---|
| M0 | Workflow: agents, hooks, CI skeleton | Done 2026-11-16 |
| M1 | Azure foundation, GitHub OIDC, budget alert | Done with gaps 2026-11-21 |
| M2 | Local app: api, web, worker, tests | Done 2026-11-23 |
| M3 | First vertical slice on AKS, metrics, experiment 1 | Done with gaps 2026-12-05 |
| M4 | Queue + KEDA worker, traces, SLO + alerts, experiments 2–3 | Done with gaps 2026-12-12 |
| M-AI | AI screenshot overview, evals in CI, experiment 5 | Done with gaps 2026-12-19 |
| M5 | Helm chart replaces the raw manifests | Done 2026-12-18 |
| M6 | Argo CD GitOps, experiment 4 | Done 2026-12-18 |
| M6b | History page and delete button | Done with gaps 2026-12-19 |
| M7 | Loki logs | Dropped (D-042) |
| M8 | Ansible-configured self-hosted runner VM | Done 2026-12-19 |
| M9 | README, write-ups, teardown | In progress |

Evidence and known gaps per milestone: [`docs/spec.md`](docs/spec.md) "Milestone status".
Plain-language explainers per milestone: [`docs/learning/`](docs/learning/). Retros:
[`docs/retro/`](docs/retro/).

## Known gaps worth stating

The full lists, each with an owner and a trigger, are in [`docs/spec.md`](docs/spec.md).
The ones a reader should know:

- **Upload is three non-atomic writes** (blob, table row, queue message). A failure between
  them can leave an orphan blob or a record stuck at `pending`; no outbox is built. How it
  would be caught: a periodic sweep for rows still `pending` after a few minutes, which
  re-queues the job or deletes the orphan.
- **A slow or hanging model is untested.** By design estimate it holds a worker for about
  35 s per image, so later thumbnails could queue up.
- **Some changes skip the evals:** `uv.lock`, `worker.py`, the chart's worker template and
  `envs/dev` don't trigger the eval suite (D-046).
- **Image IDs appear in container logs** (uvicorn and Envoy access logs; D-047). The logs
  aren't shipped anywhere today.
- **A cached description can outlive its image** after a worker crash (accepted, D-048).
- **Early AI overviews may hold a secret.** Overviews made by the first prompt (2026-12-13, before
  the repin) were not rewritten. The secret-removal step now works on a live upload (2026-12-19);
  the old overviews are deleted at teardown.
- **Alerts are proven only partly in Azure:** the storage burn-rate alert fired for real
  (experiment 2); the failed-description and failed-sync alerts are tested by replaying
  samples, not by a live firing. No alert email has been delivered: the action group has no
  email receiver yet.
- **Defense in depth not done:** egress to any host on 443, no default-deny network policy in
  the edge namespaces, Argo CD's UI has no login (no public address), the runner VM's
  outbound traffic is open.
- **The Ansible evidence** (second run with 0 changes) comes from the orchestrator's
  machine, not CI.
- **Success criterion 1 (clean subscription to running system)** is design-verified: the steps are
  written and each part was built by them, but no full rebuild from empty was run.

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
| Delivery | Argo CD syncs the Helm chart from `main` | D-050, D-051 |
| Self-hosted CI runner | Ubuntu VM (Standard_D2als_v7) configured by Ansible; one-job runners; Entra SSH sign-in | D-044, D-055 |
| Cost control | Logic App nightly AKS stop; $50 budget alert | D-017, D-052 |

## Repo layout

```
app/api/          FastAPI service (+ built React static files)
app/web/          React (Vite) frontend
app/worker/       queue worker (thumbnail, metadata, AI overview)
infra/bootstrap/  one-time Terraform state backend and CI identities
infra/terraform/  main Terraform (modules/ + envs/dev)
deploy/           Helm chart for the app, edge install, ArgoCD setup, objects outside the chart
observability/    dashboards, alert rules, SLO definition
experiments/      failure experiments: plan + results per experiment
ansible/          M8 runner VM configuration (playbooks, inventory)
evals/            AI overview eval suite and results history
docs/             spec, decisions, runbooks, evidence, retros, explainers
```

## Teardown

Not done yet: the stack stays up for the write-ups, then everything goes, with the owner's
approval for each step. The full procedure is in
[`docs/runbooks/teardown.md`](docs/runbooks/teardown.md) ([D-056](docs/decisions.md)). In short:

1. Remove the bootstrap grants that point at resources about to go (the AI eval grant first, D-043).
   Optionally (runbook step 1b) remove the runner VM through CI first, to test that the
   destroy guard blocks a deleting plan and a manual `allow_destroy` run lets it through
   (untested until then).
2. Destroy the main Terraform root locally as the owner, from a plan that is read first. CI
   can't do this: its plan is never a destroy plan, and it lacks the subscription-wide right
   to purge the soft-deleted AI account.
3. Purge anything Azure keeps soft-deleted (AI account, Key Vault).
4. Destroy the bootstrap root last, because it holds the Terraform state.
5. Prove it: `az group list` and `az resource list` across the subscription show only Azure's
   free `NetworkWatcherRG`, and Cost Management shows no new charges the next day.
