# gyazo-clone — platform engineering portfolio project

Gyazo-style image sharing (upload → short link → view) on Azure. **Cloud infrastructure integrated with AI. The app is deliberately thin; infra, delivery, observability, failure handling and running the AI screenshot overview like a production dependency (evals in CI, privacy, cost, failure handling; D-022) are the point.** Full brief: `HANDOFF.md`. Scope: `docs/spec.md`. Decisions: `docs/decisions.md` (add an entry for every non-trivial choice: context, decision, alternatives, why).

## Hard guardrails (never violate)
- Never run any command that creates, changes or deletes cloud or cluster resources, or spends money, without the user's explicit approval **in the current session**, except the four pre-approved classes in D-038 (below). The ask list below is binding.
- Never commit secrets. No keys in code, tfvars, manifests or provenance. Use workload identity / OIDC; secrets live in Key Vault.
- **Standing approval (D-038, owner 2026-12-05):** without asking, the orchestrator may (1) `terraform apply`, including approving the `apply` environment gate, when the plan has **0 destroy/replace, no IAM/role/federated-credential changes, and every changed attribute is additive or neutral for cost and security posture** (anything in the ask list below fails this test), stating any expected disruption in chat before approving; (2) start/stop the cluster, pre-approved despite its running cost; (3) `kubectl apply -k`/`-f` of manifests under `deploy/manifests/` that Helm does not own (today `namespace.yaml` and `experiments/`), from a clean checkout at `origin/main` (`git status` clean, HEAD == origin/main, SHA reported), whose PR passed a fresh reviewer, when `kubectl diff` shows nothing on the ask list (anything there fails this test) and in particular no RBAC, ServiceAccount identity, workload-identity or NetworkPolicy loosening, no Secret/SecretProviderClass changes, no new paid resources (e.g. LoadBalancer Services), no new public routes (Gateway/HTTPRoute exposure), no replica/autoscaler-max/resource-request increases beyond the measured CPU headroom, and no securityContext/PodSecurity loosening. Never with `--prune`, `kubectl delete`, or `-R` over experiment manifests; never `kubectl apply -k` on `deploy/appinsights`, `deploy/manifests`, or its `keda/`, `monitoring/` and `smoke/` folders: the chart owns those objects (D-049) and an apply would undo it. `helm install`, `upgrade`, `rollback` and `uninstall` are not covered. Experiment steps that delete or break things stay in the ask list. Class (3) has no mechanical backstop: it relies on the `kubectl diff` check, so report the applied SHA and the diff summary. If `kubectl diff` can't run, the test fails (ask). Image or registry changes that don't come from the reviewed PR are not covered; no kustomize remote bases or `helmCharts` generators. (4) D-050, once Argo CD manages the app: merge a PR that Argo CD then deploys, when a fresh reviewer approved it, CI is green and the **only** differences in the rendered chart are image digests of the existing api, worker and smoke images in the same registry (built by this repo's `build` workflow on `main` from a reviewed, merged commit, checked against the run named in the PR), or labels, annotations and comments that nothing selects on or reads (never workload-identity, Argo CD, KEDA, autoscaling, scrape or gateway annotations, or selector labels); also a `git revert` of such a merge. Every other change to the render is asked: registry, `publicBaseUrl`, probes, env and config values, AI model/token settings, ServiceAccounts and identities, NetworkPolicies, secrets, public routes, securityContext, replicas, autoscaling, resources, new object kinds and removed objects. Report the merge SHA, rendered diff and sync result. Changes to `deploy/argocd/` are always asked before they are applied. Nothing else is pre-approved. Read the plan before approving; never approve a plan you haven't read. For an infra PR the check happens **before the merge**, because `apply.yml` runs on push to `main`. `apply.yml`'s destroy/replace guard is the mechanical backstop. For class (1), report the run ID and plan summary afterwards. Review and auditor rules still apply before merge.
- **Ask the user only for** (except the four pre-approved classes above): any destroy or replace (including teardown); IAM/role assignments and federated credentials; secrets and key rotation; spending money or raising cost (new paid resources, SKU/size changes, node count or autoscaler max, log retention/ingestion, AI/token spend); security-posture changes (network exposure, API server allowlist, run command, firewall/NSG rules, auth or key-access settings, retention, soft-delete or purge protection, Key Vault access); deleting data or resources; changes to environment protection, branch protection, required checks, `apply.yml` or its guard, the state backend or OIDC trust; any other command that creates, changes or deletes cloud or cluster resources (including `kubectl`/`helm`/`az` mutations) outside the four pre-approved classes. The owner alone edits `.claude/settings.json`, hooks and the permission mode. Everything else — branches, commits, PRs, merging green+reviewed PRs, other repo settings, tool installs, routine decisions — proceed and report. Record non-trivial decisions in `docs/decisions.md`.
- Prove work: run fmt/validate/tests/lint and show output. Never claim "works" without evidence.
- Resist scope creep: no login, social, editing, video. The AI overview (M-AI) is core scope, not creep. Out-of-scope ideas go to `docs/spec.md` → "Later".

## Repo layout
```
app/api/          FastAPI service (+ built React static files)
app/web/          React (Vite) frontend
app/worker/       queue worker (thumbnail/metadata; pluggable processor)
infra/bootstrap/  one-time Terraform state backend
infra/terraform/  main Terraform (modules/ + envs/dev)
deploy/helm/      the app's Helm chart (live, D-049)
deploy/argocd/    Argo CD setup (M6, D-050)
deploy/manifests/ namespace, SecretProviderClasses, experiments; old manifests kept for undo
observability/    dashboards, alert rules, SLO definitions
experiments/      failure experiments: plan + results per experiment
ansible/          M8 runner VM config
docs/             spec, decisions, diagrams/, runbooks
```

## Commands
- Terraform: `terraform -chdir=infra/terraform/envs/dev fmt -recursive && terraform -chdir=... validate`; `tflint --recursive`
- Python (uv): `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`
- Web: `npm --prefix app/web run lint|test|build`
- K8s: `kubectl apply --dry-run=server -f ...` (prompt), `helm lint deploy/helm/*`
- Workflows: `MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W):/repo" -w /repo rhysd/actionlint:1.7.7` — same image as CI, includes shellcheck (YAML parsing alone misses expression/context errors)
- IaC scan: `uvx --python 3.12 --from checkov python -m checkov.main -d . --compact` (`uvx checkov` fails on Windows)

## Conventions
- Azure naming: `<type>-gyazo-<env>` (e.g. `rg-gyazo-dev`); storage/ACR: `stgyazo<env><suffix>`. Tags on everything: `project=gyazo-clone`, `env`, `owner`, `managed_by=terraform`.
- Region: set in `envs/dev/terraform.tfvars` (non-secret only).
- Pin provider and chart versions. Prefer AKS add-ons/managed options over self-installed when equivalent.
- Branch per task, worktree per parallel task: `git worktree add ../gyazo-clone-<task> -b <type>/<task>` (`feat|infra|fix|docs|exp`). One writer per set of files.
- Commits: conventional (`infra: add network module`). Small PRs; CI must be green.
- After resolving a rebase/merge conflict, run `git diff main -- <files>` and read it before committing; a conflict resolution is a new change and goes back to the reviewer.
- Test keys and tokens are low-entropy fakes (e.g. `"fake" * 5`), never realistic random strings: gitleaks scans every commit on the branch, not only the final tree.
- Before reporting a PR ready: run the `reviewer` subagent on the diff and fix findings. For changes under `app/` (and the M-AI processor), the orchestrator also runs the built-in `/security-review` (a slash command; subagents can't run it), puts its summary in the PR, and fixes each finding or records it in `docs/decisions.md` or the milestone known-gaps table.
- After each milestone: retro — propose edits to this file, hooks, or skills; user approves.
- After each milestone: the `tutor` writes the milestone explainer (`docs/learning/mN.md`) before the milestone is presented as done; the auditor checks it exists. Reviewers reject a tutor PR that touches anything outside `docs/learning/`.

## Agents (`.claude/agents/`)
- `researcher` — read-only; verify Azure/K8s facts against current docs before decisions.
- `infra-writer` — writes Terraform/manifests/Helm per these conventions; runs fmt/validate.
- `reviewer` — read-only review of a diff for security, IAM, cost, correctness.
- `auditor` — read-only check of the orchestrator's *process* (delegation, review coverage, evidence behind claims) before anything is presented for approval.
- `pm` — read-only scope and schedule keeper: run at each milestone start and close, and before any work not in the current milestone plan; forecasts from actual pace against the target date in `docs/spec.md` → "Schedule".
- `tutor` — teaches the owner: explains concepts, PRs, decisions and dashboards on request (why first, AWS equivalents, repo-anchored, check-yourself questions); writes only under `docs/learning/`. At each milestone close it writes `docs/learning/mN.md`.

## Orchestration rules (from the M1 lessons)
- Researcher before any decision or unfamiliar API. Infra-writer makes Terraform/manifest edits; the orchestrator doesn't hand-edit IaC except trivial typos, and those still get reviewed.
- **Any commit after the reviewer's last approval goes back to the reviewer**, including "small" fixes made during an apply.
- **The last review before a merge or apply is a fresh reviewer** (a new agent, not a resumed one). Resumed reviewers are fine for checking fixes, but they remember the earlier diff and their own reasoning.
- After any `.tf` edit, run the full suite (fmt, validate both roots, tflint, checkov) before committing, not just the check you think is relevant.
- Auditor sign-off before presenting a plan for apply, a merge, or a milestone as done.
- Live verification (apply, drift re-plan, CI OIDC run) is a required step: some bugs only show up there.

## Orchestration rules (from the M3 lessons)
- Before merging or applying anything that changes `azurerm_kubernetes_cluster` (or other AKS config), start the cluster (aks-power; pre-approved, D-038) and confirm it is Running; plan/validate can't see power state. This includes merging an infra PR, since `apply.yml` runs on push to `main`. Once the owner registers it in `.claude/settings.json`, the `aks_power_check.py` hook asks for confirmation on `terraform apply` or `gh workflow run apply.yml` while the cluster is Stopped; it doesn't see merges, so this rule stays primary.
- All Kubernetes manifests, kustomizations and Helm/Argo files, including those under `experiments/` and `deploy/manifests/experiments/`, go through `infra-writer`, also when written alongside app code.
- Measure CPU headroom with `kubectl describe node` (Allocated resources), never by summing container requests; check it before adding any workload or add-on.
- Experiments follow the run rules in `experiments/README.md` (scripted evidence capture, gate on the last event).

## Orchestration rules (from the M4 lessons)
- Experiment and ops scripts: a timeout on every wait and an `EXIT` trap for every undo step; check wait conditions against the tool's real output first (details in `experiments/README.md`).
- New Azure resource types: check provider registration in the plan (`az provider show -n <ns> --query registrationState`) and ask for any registration with the IAM/billable batch. azurerm 5.x doesn't register providers and ci-apply can't.
- While a long-running step is in flight, any new owner message first triggers a status check of that step (read the background task's output) before answering.
- Third-party libraries that read their own config (env vars, kwargs): at least one test exercises the library's real config resolution, not a mock of it.

## Retro rules (from M1)
- Label every claim: **verified** (evidence: run ID, command output), **design-verified** (read the code/docs only) or **untested**. A no-op apply proves "no drift", never "CI created it" or "the write path works".
- Dependabot: major-version action bumps go to the reviewer. Anything touching `apply.yml` also needs one manual `workflow_dispatch` apply run (gate approved by the owner, or by the orchestrator when the plan qualifies under D-038) before it counts as proven.
- New CI job → decide in the same PR whether it is a required check on `main`, and record why. Keep required-check names equal to job `name:` fields.
- Milestone close: `docs/spec.md` → "Milestone status" gets an evidence list and a known-gaps table (each gap has an owner and a "close by" trigger, e.g. "before M3 creates AKS"). The auditor checks it exists before sign-off.
- At milestone start, map each acceptance criterion to at least one planned evidence item that tests it end to end as written (e.g. "from internet" means through the public LB with real credentials), not at close.
- A gap whose trigger is "Mx close" that isn't done by then is re-targeted in the close-out table with a reason, never silently carried.
