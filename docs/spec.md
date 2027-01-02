# Spec — Gyazo-style image platform on Azure

## Goal
Demonstrate platform engineering on Azure, integrated with AI: reproducible infra (Terraform), GitOps delivery, OIDC CI, built-in observability with an SLO, documented failure experiments, and an AI screenshot overview run like a production dependency (evals in CI, privacy, cost and failure handling). The product is a vehicle; the platform and the way the AI step is operated are the point.

## Product scope (single-user demo)
- **Upload:** `POST /upload` (multipart) with the owner API key (`X-API-Key`). Clients: web UI (paste / drag-drop / file picker) and ShareX custom uploader. Same endpoint.
- **Types:** PNG, JPEG, GIF, WebP. Size cap (default 10 MB). Validated by magic bytes, not just extension.
- **Links:** the response has `url` (`https://<host>/i/<id>`, the image itself) and `page_url` (`https://<host>/v/<id>`, the page around it, D-047); `id` = 22 chars base62 (~128 bits random), unguessable.
- **View:** `GET /i/<id>` is public; the API redirects (302) to a user-delegation SAS URL for that blob, valid ≤ 5 minutes. Image bytes never stream through the API.
- **Image page:** `GET /v/<id>` is public and serves the web UI: the image (through `/i/<id>`), the AI description, a copy-link button, size and type. An invalid or unknown ID gets the same page with status 404. Not cached, not indexed (`Cache-Control: no-store`, `X-Robots-Tag: noindex`). After an upload the web UI goes here. Visual spec: `docs/design/ui-mockup.html`.
- **Recent uploads:** the upload page shows the last 4 uploads made in this browser. The IDs are kept in `localStorage` only; there is no public listing endpoint and no public gallery (D-047).
- **History and delete (M6b, D-048):** a History page lists every upload, newest first and in pages, and deletes one after a confirmation. Listing and deleting need the owner key (`X-API-Key`), checked by the API; without it they answer 401. Delete removes the image blob, the thumbnail and the table row; a lifecycle rule removes the old blob versions later (D-048 addendum).
- **Processing:** async worker generates a thumbnail + reads metadata; row status `pending → ready | failed`. The page shows the image regardless; thumbnail/description are optional enrichments.
- **AI overview (M-AI):** the worker asks a vision model for a short overview of the screenshot (app, visible text, any error message). It is a separate step with its own status, so a failed or slow model call never blocks the upload or the view. Design requirements: "AI overview" below.
- **Owner key:** stored in Key Vault, mounted via the Secrets Store CSI driver. Web UI keeps it in `localStorage` → requires a strict CSP (no inline scripts, no third-party script origins).
- **Abuse limits:** KEDA `maxReplicaCount` caps worker throughput; ingress rate limit on `/upload`.

## Non-goals
User accounts/login, multi-tenant, social features, editing tools, streaks/gamification, video (MP4), custom domains per user, HA/multi-region, backups beyond storage soft-delete.

## AI overview (M-AI) — design requirements
Core scope (owner decision, 2026-11-25): the project shows cloud infrastructure integrated with AI, so the overview is a milestone, not a stretch. Model, hosting and region are chosen at M-AI start with the researcher and recorded in `docs/decisions.md`. Preference: a model hosted in our own Azure subscription, called with workload identity (no API keys).
- **Evals (required, part of the milestone):**
  - **Labeled set:** 30–50 screenshots in the repo, each with the facts its overview must contain: app, key visible text, error message. Include hard cases: blurry or tiny text, dark mode, non-English, and screenshots with sensitive content (synthetic only, never real secrets).
  - **Automatic scoring:** required facts present; nothing claimed that isn't in the image (hallucination check); length limit; sensitive values not repeated back.
  - **Model-as-judge:** only for the fuzzy checks, with a sample of its grades spot-checked by hand and recorded.
  - **Tracking:** pass rate, cost per image and latency, recorded per run. The suite runs in CI on any change to the prompt, model or processor, and a drop below the threshold fails the build.
- **Privacy:** screenshots often contain passwords, emails and private chats. Before the first real call, decide and document:
  - whether the model provider keeps or trains on inputs
  - whether overviews are generated from the stored blob or in memory
  - how long images and overviews are kept (see the retention gap in M2)
  - whether private endpoints are worth their cost here
- **Cost and abuse:**
  - Cache overviews by image content hash, so a re-upload isn't processed twice.
  - Cap output tokens.
  - Reuse the upload rate limit and the KEDA `maxReplicaCount` cap.
  - Emit cost per image as a metric.
  - Track spend against the $50 budget (D-017). Eval runs call the model too: cap each CI run, by sample size or a cost ceiling, and run the full set only when the prompt, model or processor changes.
  - CI needs model access without a stored key (GitHub OIDC). Neither CI identity has a model role today, and adding one is an IAM change that needs owner approval.
- **Security:**
  - Render the overview as plain text, never HTML: model output is untrusted, and the page keeps the owner key in `localStorage`, so HTML output would be a stored-XSS path.
  - Treat text inside screenshots as untrusted model input (prompt injection). The model has no tools or credentials, so the worst case is a bad overview, never an action.
- **Failure handling:**
  - Timeouts and bounded retries on the model call.
  - Overview status `pending → ready | failed`, separate from the thumbnail.
  - The page renders without an overview.
  - A failure experiment: the model endpoint is unavailable, and uploads and views still succeed.

## Later (only after the required milestones, each optional)
- Semantic search / RAG / agents over overviews (one model call per image is not RAG). The owner's idea (2026-12-30), planned as "Snaps v2" after the live demo: ask in plain words for a past upload and get the matching images back. In three steps, each useful by itself:
  1. **Semantic search:** the worker also stores an embedding of each overview; a search box on the History page finds images by meaning.
  2. **RAG chat:** the model answers questions from the top matches, with links to the images.
  3. **Agent:** the model chooses between read-only tools (search, filter by date, open one image). No delete or other write tools at first.

  To settle before building: retrieval evals in CI (question → expected image), prompt injection through text in screenshots that ends up in overviews, access only with the owner key (like History, D-048), embeddings deleted together with their image (D-048), privacy of the questions sent to the model (D-043), and cost. Step 3 gives the model tools, so the "no tools or credentials" premise in the AI overview's security requirements has to be revisited first. It needs an embedding model deployment and a model role for the API identity (both owner approval), and the Azure environment, so it conflicts with teardown.
- Loki logs correlated with traces (was M7; dropped by D-042). App-log export is also off for privacy (D-040), so it would first need a log-content decision.
- Private endpoints for storage/Key Vault (cost vs. security trade-off, see decisions). The M-AI privacy decision may pull this forward.
- CI-opened image-bump PRs through a GitHub App (postponed by the owner 2026-12-17; until then digests are bumped by hand in reviewed PRs, D-050).
- CDN (Azure Front Door, the CloudFront equivalent): skipped for now. Images are served through per-view SAS links that expire within 5 minutes, which a shared cache works against. The monthly base fee would also take most of the $50 budget for a one-user demo. Worth it at real scale with public or long-lived content.

## Success criteria (= definition of done)
1. Clean subscription → running system using `infra/bootstrap`, `infra/terraform` and documented steps.
2. Delivered via ArgoCD; CI uses GitHub OIDC (no long-lived Azure secrets in GitHub).
3. Grafana dashboards, alerts, and ≥1 SLO (edge availability: 99.5% of requests on the public HTTPS listener (Envoy) are not 5xx, over 30 days, with a multi-window burn-rate alert; defined in `observability/slo.md`) working against real traffic. The SLI moved from the api's `GET /i/*` to the edge in D-039 ("Decision — SLO and alerts"), after experiment 1 showed client 503s that the api's metrics never counted. The edge SLI does not see DNS failures, failures after the 302 redirect to blob storage, or outages while there is no traffic (0/0 never fires).
4. Five failure experiments run and written up (hypothesis, method, dashboards, recovery, lessons): 1 kill pod (M3); 2 break storage access (remove role assignment) and 3 saturate queue (M4); 4 bad deploy + rollback (M6); 5 model endpoint down (M-AI). Numbers are IDs from when each was planned, so 5 runs before 4.
5. README: architecture diagram, cost notes, teardown steps, decisions log.
6. AI overview live, with its eval suite gating CI (pass rate, cost per image and latency tracked).
7. Torn down after verification; teardown verified (no billable resources remain).

## Milestones
| # | Milestone | Effort | Verification |
|---|---|---|---|
| M0 | Workflow: CLAUDE.md, agents, hooks, CI skeleton, repo on GitHub | 0.5 d | Hooks fire; CI green on a test PR |
| M1 | Azure foundation: bootstrap state, RG, VNet, ACR, storage, Key Vault, identities, GitHub OIDC; budget alert | 1–2 d | `terraform plan` reviewed → apply (approved); CI `plan` runs via OIDC |
| M2 | Local app: API + web + worker, tests, Azurite, ShareX against localhost | 1–2 d | pytest/ruff/vitest green; ShareX upload → link works locally |
| M3 | **First vertical slice on AKS:** raw manifests, ingress, workload identity, metrics + 1 Grafana dashboard; experiment 1 (kill pod) | 2 d | Upload/view from internet; dashboard shows RED metrics; experiment write-up |
| M4 | Queue + KEDA worker, OTel traces (App Insights, D-039; was Tempo), SLO + alerts; experiments 2–3 | 2 d | Trace spans API→queue→worker; burn-rate alert fires in experiment |
| M-AI | AI screenshot overview: vision model (preferably keyless via workload identity; an API key would live in Key Vault and needs its own decision), eval suite in CI, privacy/retention decisions, cache + cost metric, graceful failure (see "AI overview"). After M4 because it needs the queue worker and traces. | 2–3 d | Eval suite green in CI with pass rate, cost/image and latency recorded; a prompt change that drops below threshold fails the build; model-down experiment (5): upload/view still work |
| M5 | Helm chart replaces manifests | 1 d | `helm lint`/template diff; redeploy no downtime |
| M6 | ArgoCD GitOps; CI bumps image tag; experiment 4 (bad deploy + rollback) | 1–2 d | Git commit → synced deploy; rollback documented |
| ~~M7~~ | ~~Logs (Loki) correlated with traces~~ Dropped 2026-12-13 (D-042); moved to "Later" | — | — |
| M6b | History page and delete button, behind the owner key (D-048); first feature shipped through ArgoCD | 1 d | Without the key: 401, nothing listed or deleted. With it: all uploads listed, including ShareX; a deleted image's `/i/`, `/v/` and thumbnail are gone |
| M8 | Ansible-configured self-hosted runner VM in VNet | 1 d | Playbook idempotent (2nd run = 0 changes); runner picks up a job; CI check proves no job triggered by `pull_request`, `pull_request_target` or a non-main push targets the self-hosted label, and the self-hosted job has a `main`-only guard (D-044) |
| M9 | README, write-ups, cost notes, teardown | 1 d | Fresh-read review; `az resource list` empty after destroy |

Cost control: AKS 1 small system node pool (+ autoscaler min 1), stop cluster (`az aks stop`) when not working, budget alert, teardown at the end.

## Schedule
**Target: all required milestones done, including the M9 demo and verified teardown, by Monday 2026-12-21** (owner, 2026-12-13; moved from Thursday 2026-12-17 after the first `pm` forecast). Kept by the `pm` agent. **2026-12-16 (owner): no hard stop.** The date is a goal; nothing is cut to meet it.

| Milestone | Estimate | Started | Done | Actual (calendar days) |
|---|---|---|---|---|
| M0 | 0.5 d | 2026-11-16 | 2026-11-16 | ~1 |
| M1 | 1–2 d | 2026-11-16 | 2026-11-21 | ~5 |
| M2 | 1–2 d | 2026-11-21 | 2026-11-23 | ~2 |
| M3 | 2 d | 2026-11-23 | 2026-12-05 | ~12 |
| M4 | 2 d | 2026-12-05 | 2026-12-12 | ~7 |
| M-AI | 2–3 d | 2026-12-12 | 2026-12-19 | ~7 |
| M5 Helm | 1 d | 2026-12-16 | 2026-12-18 | ~2 |
| M6 ArgoCD + exp 4 | 1–2 d | 2026-12-16 (alongside M5) | 2026-12-18 | ~2 |
| M6b History + delete (D-048) | 1 d | 2026-12-17 (go-live, alongside M5/M6) | 2026-12-19 | ~2 |
| M8 Ansible | 1 d | 2026-12-18 | 2026-12-19 | ~1 |
| M9 README, demo, teardown | 1 d | | | |

Started = the previous milestone's done date (inferred; M0 from the first commit), except M5, M6 and M6b, which ran alongside M-AI and each other (their own start or go-live dates), so Actual includes any gaps between milestones. Done = the milestone status heading or sign-off merge. All are calendar days, not hours worked.

## Milestone status

### M1 — complete with gaps (2026-11-21)
Evidence:
- No-op apply from `main` via CI (run 44968065880, manual `workflow_dispatch` on `main`): plan job, then the apply job behind the `apply` environment's required-reviewer gate. 0 added, 0 changed, 0 destroyed. The plan artifact's SHA-256 digest matched at upload and download.
- CI `plan` via OIDC (PR run 44967945871), in the `plan` environment, whose `AZURE_CLIENT_ID` is the read-only `id-gyazo-ci-plan` (pr.yml).
- Repo settings (not in Terraform; checked with `gh api` on 2026-11-21): `apply` environment requires reviewer szargo5329 and protected branches only (self-approval allowed: a solo-owner gate, not two-person review); `main` requires checks detect, actionlint, checkov, gitleaks, terraform fmt/validate/tflint and terraform plan (the two terraform checks were added on 2026-11-21 after review; a skipped job still satisfies a required check; now 9, see M2), linear history, no force push or deletion.
- Resources were created by the human-approved local applies (M1 PR #3; the table migration in D-015). The CI runs show convergence, not creation.

Known gaps (each has an owner and a trigger):

| Gap | Owner | Close by |
|---|---|---|
| ~~ABAC negative test: acting as ci-apply, a role-assignment write targeting ci-apply itself should fail with 403 `AuthorizationFailed`.~~ Closed 2026-11-25. **Verified:** run 45751807956 (`abac-check.yml`, `workflow_dispatch` on `main` 35bc0e4, owner approved the `apply` gate), after the bootstrap condition change. 1 self-grant AcrPull → denied (ABAC condition); 2 non-allowlisted Reader → denied (ABAC condition); 3 control AcrPull → api → allowed, then deleted. `az role assignment list` afterwards shows no AcrPull or Reader on the api identity. | owner runs it (IAM); orchestrator prepares it | Closed before the first M3 apply |
| Destroy guard: neither the blocking path nor the `allow_destroy` override has run live; only the pass-through path has. | orchestrator | Before M9 teardown, at the latest |
| ~~Budget alert at 50% only; a 90% actual-spend alert is pending (D-017).~~ Closed 2026-11-24: owner added the 90% actual alert to the $50 budget in the portal (owner-reported, not agent-verified). | owner (portal) | Closed before M3 |
| ~~ci-apply write path unproven: every CI apply so far was a no-op, so no write has run as ci-apply.~~ Closed 2026-11-28. **Verified:** apply run 46086388889 (owner approved the `apply` gate) created `module.aks.azurerm_role_assignment.control_plane_pip_reader`: the first real write by ci-apply, and an assignment of an allowlisted role passed the ABAC condition (complements the M1 negative test, run 45751807956). | owner watches the first apply | Closed at the first M3 apply with real changes |
| ~~`setup-uv` / `setup-node` (bumped in #4) not yet exercised: python/web CI jobs skip until `app/` exists.~~ Closed: python and web jobs ran green on PR #9 (head fe50d7f). | orchestrator | Closed in M2 |

### M2 — complete (2026-11-23)
Code merged in PR #9 (6e3ea54); diagrams in PR #10 (20d7957).

Evidence:
- **Acceptance (verified, owner, 2026-11-23):** ShareX 22.4 with `app/sharex/gyazo-clone-local.sxcu` → `POST /upload` 201 → link copied → `GET /i/<id>` 302 → image shown in the browser. API log shows both requests; `/api/images/<id>` reports `ready`, 158×55, with a thumbnail. ShareX needed "After capture tasks → Upload image to host" turned on (now in `docs/local-dev.md`).
- **Verified (CI):** PR #9 head fe50d7f, all 9 checks green, including `e2e (compose + smoke)` (15/15).
- **Verified (`gh api` required_status_checks, 2026-11-23):** all 9 are required on `main`. The three M2 jobs were made required: python lint/test and web lint/test/build because they are the app's only unit gates, and e2e because it is the only check that runs the services together.
- **Verified (local + CI):** `uv run pytest -q`: 82 passed (API routes, auth, the early upload guard, validation, CSP headers, SAS shape, the Entra signer with a stubbed key service: caching, refresh, `skoid`/`sktid`, TTL; worker processing, crash/poison/OOM/deleted-record paths, the 40 MP bomb cap, queue encoding on both clients). `npm test`: 12 passed.
- **Verified (local + CI):** `scripts/smoke.py` against `docker compose` (Azurite + API + worker): 15/15 checks. Bad key → 401, non-image → 415, upload → 201, worker → ready with a 320×160 WebP thumbnail, `/i/<id>` → 302 to a SAS returning identical bytes, tampered SAS → 403, unknown id → 404, strict CSP.
- **Verified (local):** real browser (desktop app pane): paste → link → thumbnail, with no console or CSP errors. Screenshots: `docs/diagrams/ui-m2-*.jpg`.
- **Verified (local + CI build):** `vite build` output has no inline scripts or styles (`scripts/check-csp.mjs`, negative-tested).

Known gaps:

| Gap | Owner | Close by |
|---|---|---|
| ~~Entra signing path (user-delegation key) untested: Azurite can't issue one (D-019).~~ Closed 2026-11-27. **Verified:** `scripts/smoke.py` through `kubectl port-forward` against the first AKS deploy (PR #22): 15/15 passed, including the user-delegation SAS returning identical bytes and a tampered SAS refused with 403. | orchestrator | Closed at the first AKS deploy (M3) |
| ~~Ingress rate limit on `/upload` (spec) not in M2; it belongs to the gateway.~~ Fixed in code (D-028): BackendTrafficPolicy on `gyazo/api-upload`, 10 requests/minute per client IP. **Verified locally** (k3s: 10x 200 then 429). Closed 2026-11-28. **Verified (live AKS):** 12 `POST /upload` without a key from the owner's machine through the public gateway → 10×401 (the api) then 2×429 (the gateway). | orchestrator | Closed in M3 (live verification on AKS) |
| ~~Docker base images pinned by tag, not digest; no image scan yet.~~ Fixed in code (D-026): tag@digest pins, Trivy gate in `build.yml`. **Verified locally** (both images scan clean). Closed 2026-11-28. **Verified:** build runs 46189147068, 46191048494 and 46212944836 on `main` succeeded on `main` (push events) and pushed images that the pods then pulled. In `build.yml` the `build` job runs Trivy with exit-code 1 and saves the scanned image as an artifact; `push` has `needs: build` and pushes that artifact, so each pushed image passed the gate. | orchestrator | Closed in M3 |
| Trivy gates on fixable HIGH/CRITICAL only; no periodic full report of unfixed CVEs (D-026). | orchestrator | M4 (with alerts) |
| Nightly AKS stop (D-025) fails silently if GitHub disables scheduled workflows after 60 days of repo inactivity. Backstop: the budget alerts (D-017). | owner | M9 (or when the repo goes quiet) |
| Only one registry may exist in `rg-gyazo-<env>` (AcrPush is RG-scoped, D-024); not enforced in code. | orchestrator | ~~M3 close~~ carried into the M3 known-gaps table (re-targeted to M4 threat review) |
| Upload isn't atomic: if the table insert or enqueue fails after the blob write, an orphan blob (or a `pending` record with no job) is left. | orchestrator | M4 (janitor/expiry with the queue work) |
| ~~The early body-size check trusts `Content-Length`; a lying client is still cut off at cap+1 bytes in the route, but Starlette may spool up to the real body.~~ Fixed in code (D-028): Envoy buffers `/upload` bodies and refuses anything over 10304Ki with 413 before the API sees it. **Verified locally** (k3s: limit exact to the byte, chunked and PUT included). Closed 2026-11-28. **Verified (live AKS):** a chunked `POST /upload` of 10,551,297 bytes (one byte over the cap, no `Content-Length`) from the owner's machine → 413. The exact-to-the-byte boundary and PUT were checked locally only. | orchestrator | Closed in M3 (live verification on AKS) |
| No alerting on stuck jobs: a poison job retried about 2,300 times unnoticed (see lesson). Need an alert on queue message age / dequeue count. | orchestrator | M4 (SLO + alerts) |
| No image retention policy: images are kept until teardown (storage soft-delete only). Screenshots often hold secrets, so decide how long images (and later overviews) live and enforce it (lifecycle rule or janitor). **Partly covered (D-048 addendum, applied 2026-12-17; no policy run seen yet):** a lifecycle rule removes old versions of deleted or replaced images, estimated at about 9 days after the delete. Images nobody deletes are still kept until teardown. | orchestrator proposes, owner decides | M4 (janitor), and before M-AI stores any overview |
| Egress allows TCP 443 to any host (D-027); no FQDN-level restriction. Exfiltration path if a pod is compromised. | orchestrator proposes, owner decides (cost) | M4 threat review (Cilium FQDN policy or firewall) |
| ~~Cilium CIDR semantics untested: confirm the 443 rule does not allow in-cluster traffic (curl from the api pod to another pod/node IP on 443 must fail). Not run at the first deploy.~~ Closed 2026-11-27. **Verified:** Python socket connects from the api pod (`kubectl exec`): worker pod :443 and :8000, CoreDNS pod :443, node IP :443 and example.com:80 all TIMEOUT (dropped); blob storage :443 CONNECTED (control). | orchestrator | Closed in M3 |
| Residual: the AKS API server endpoint is reachable from pods on 443 (Cilium treats it as outside the cluster, so the 443-anywhere rule admits it). Pods hold no Kubernetes token (automount off; the workload identity token's audience is Entra only), so they can reach it but not authenticate. | orchestrator | M4 threat review |
| Image digests are hand-pinned (in the chart's `values.yaml` since 2026-12-17, before that in `kustomization.yaml`); pinning is not automated. (Digests exist in ACR. **Verified:** both pods pulled them at the first apply on 2026-11-27.) | orchestrator | M6 (ArgoCD) |
| ~~No `ephemeral-storage` requests/limits on containers (emptyDirs have `sizeLimit` only).~~ Closed 2026-12-17: set in the Helm chart, installed as revision 1 (D-049). The sizes are estimates. | orchestrator | Closed in M5 |
| ~~Label `app.kubernetes.io/managed-by: kustomize` becomes wrong when Helm takes over.~~ Closed 2026-12-17: the chart sets `Helm` on every object it owns (D-049). The Namespace and SecretProviderClasses are not in the chart. | orchestrator | Closed in M5 |
| ~~Ingress to api admits every pod in `envoy-gateway-system`, not only the proxy pods.~~ Fixed in code (D-028): the rule also needs the proxy pod labels of Gateway `edge/public`. **Verified locally** (k3s: proxy reaches the api, another pod in the namespace is refused). **Positive path verified on AKS (2026-11-28):** the Envoy proxy reaches the api through the policy (public `/healthz` → 200, uploads reach the api). **Untested on AKS:** the negative case (a non-proxy pod in `envoy-gateway-system` refused by Cilium); the positive path alone doesn't show the label selector is enforced. Closes with that negative test. | orchestrator | ~~M3 close~~ carried into the M3 known-gaps table (re-targeted to M4 threat review) |
| No NetworkPolicy (default deny) in `envoy-gateway-system`, `cert-manager` or `edge` (D-028). | orchestrator | M4 threat review |
| uvicorn trusts `X-Forwarded-For`/`-Proto` from the whole pod CIDR `10.244.0.0/16`, not only the Envoy proxy pods (D-028). A compromised pod that can reach the api could forge its client IP, but NetworkPolicy already limits api ingress to the proxy pods. | orchestrator | M4 threat review |
| Envoy Gateway and cert-manager images are pinned by tag through the chart version, not by digest; `envoy-gateway-system` enforces PSA baseline until the AKS install shows no restricted warnings (D-028). Chart digests matched the README pins at the AKS install (2026-11-28); the images inside are still tag-pinned. **PSA, verified (2026-11-28):** `kubectl label --dry-run=server --overwrite ns envoy-gateway-system pod-security.kubernetes.io/enforce=restricted` → labeled, no warnings, so the namespace can move to enforce restricted (proposed; `namespaces.yaml` not changed yet). | orchestrator | ~~M3 close~~ carried into the M3 known-gaps table (re-targeted to M4 threat review) |
| ~~`--forwarded-allow-ips` only takes effect after CI builds the new api image and its digest is repinned in `deploy/manifests/kustomization.yaml`.~~ Closed 2026-11-28. **Verified (live AKS):** after the public uploads above, the api log shows the caller's real public IP on all 10 upload lines and no 10.244.x.x address (`--forwarded-allow-ips` plus `externalTrafficPolicy: Local` through the Azure LB). | orchestrator | Closed before the gateway went public (M3) |
| ~~D-029 public-IP reader grant is design-verified only (cloud-provider-azure source). Confirm when the first gateway LoadBalancer Service gets the static IP (no `AuthorizationFailed` in `kubectl describe svc`).~~ Closed 2026-11-28. **Verified (live AKS):** Gateway `edge/public` Programmed=True with address 172.169.202.160 (= `pip-gyazo-dev`); the LoadBalancer Service events show EnsuringLoadBalancer → EnsuredLoadBalancer and no `AuthorizationFailed`. Still true: ci-apply's ABAC allows this role to go to any non-CI principal in the RG; review enforces the intended assignee (D-029). | orchestrator | Closed at the first edge install (M3) |
| Owner's Key Vault Secrets Officer role (vault scope) was assigned by hand on 2026-11-27 to set `owner-api-key`; it is not in Terraform (drift). Codify it in the keyvault module or record why it stays manual. | orchestrator proposes, owner decides (IAM) | ~~M3 close~~ carried into the M3 known-gaps table (re-targeted to M4 threat review) |
| `scripts/smoke.py` runs by hand through a port-forward; there is no post-deploy smoke in CI. **In progress (D-030):** an in-cluster smoke Job (`deploy/manifests/smoke`) runs it against the public URL with the owner key from Key Vault, so in the normal workflow no human or agent handles the key; run by hand with `kubectl create job --from=cronjob/smoke`. **Applied 2026-11-28** (server dry run, then apply). **First run** (`smoke-20261128194033`): the CSI mount of `owner-api-key` as `id-gyazo-smoke-dev` worked without the webhook label (**verified**), and the pod reached Envoy through the smoke NetworkPolicy (reached Envoy and received its staging certificate, **verified**), then failed with `CERTIFICATE_VERIFY_FAILED` because the staging CA isn't trusted (expected). **Full run verified (2026-11-28):** `smoke-20261128195641` passed 15/15 in the cluster against the public HTTPS URL, key from Key Vault via CSI as `id-gyazo-smoke-dev`; `smoke-20261128200935` passed 15/15 again after the D-033 trim. The manual-Job part of this gap is closed; the CI/post-deploy part stays open for M6. Still **untested:** whether the in-cluster request short-circuits to Envoy or hairpins through the Azure LB (not observed). Prerequisites done: smoke identity created by CI apply run 46189147028, client ID pinned in the service account and SecretProviderClass, first `gyazo-smoke` image pushed by build run 46189147068 and its digest pinned. It doesn't exercise the Azure LB itself (D-030). The M6 ArgoCD PostSync hook reuses the Job template. | orchestrator | M6 (ArgoCD post-sync); ~~the manual Job by M3 close~~ (done 2026-11-28) |
| `app/smoke/uv.lock` is a second lock file (D-030): its httpx/pillow versions can drift from the root `uv.lock` that CI's e2e runs `smoke.py` with. Repo-wide, no Dependabot `uv`/`pip` ecosystem updates either lock (only Trivy's fixable-CVE gate on the images). | owner, orchestrator | M4 |
| Key Vault Secrets User is vault-wide for the api and smoke identities (D-027, D-030): both can read every secret in `kv-gyazo-<env>`. Same reach today (only `owner-api-key`); a second secret would widen both. Move to per-secret role assignments or a separate vault. | orchestrator proposes, owner decides (IAM) | Before any second secret is added to the vault |

Lesson: the local compose stack had been running images built before the reviewer fixes landed, so a stale test job (fake id, no record) retried about 2,300 times over roughly a day and a half on the old worker. **Verified (compose log, 2026-11-23):** after `docker compose up -d --build`, the worker on `main` logged "no longer exists; dropping job" on the first pass and did not see the job again past the 60 s visibility window (the deleted-record path from D-020). Local stacks need a rebuild after pulling; `docs/local-dev.md` now says so.

### M3 — complete with gaps (owner signed off 2026-12-05)
M3 work merged in PRs #13–#36 (last: ec2a481). Experiment write-up: [`experiments/01-kill-pod/results.md`](../experiments/01-kill-pod/results.md). Retro: [`docs/retro/m3.md`](retro/m3.md).

**Signed off 2026-12-05 as "complete with gaps"** (owner: "you have my permission to sign off"). The two sign-off conditions (rows 1 and 2 of the known-gaps table) were met by the owner on 2026-12-05: (1) a ShareX upload with the key from the owner's machine through the Azure LB, then a view of that link; (2) dashboard `gyazo-red-dev` rendered in the portal: the Worker row with data for that upload, and the API row's request-rate panel with series for `/upload` and `static` (second owner screenshot). Everything else in the table carries forward with its own trigger. The retro proposals P1–P11 were approved by the owner the same day ("Yes") and applied in the sign-off PR.

Evidence, by acceptance criterion ("Upload/view from internet; dashboard shows RED metrics; experiment write-up"). Every cluster change below was owner-approved in chat (short quotes in each bullet) and run by the orchestrator unless it says CI or owner-run.

**1. Upload/view from the internet**
- **Verified (2026-11-28): edge install and public exposure (D-028, D-029).** Owner approval: "Approved; steps 0-4". `deploy/edge/README.md` steps 0–4 ran as written; chart digests matched the README pins (gateway-crds-helm and gateway-helm v1.10.0, cert-manager v1.21.3). GatewayClass `eg` Accepted; Gateway `edge/public` Programmed=True on 172.169.202.160 (= `pip-gyazo-dev`); LoadBalancer Service events EnsuringLoadBalancer → EnsuredLoadBalancer with no `AuthorizationFailed` (D-029 binding).
- **Verified (2026-11-28): Let's Encrypt production certificate.** Owner approval: "Apply; trim to 1 node" (covered this apply and the D-033 trim). Before it, the staging certificate `gyazo-tls` was READY=True with issuer "C=US, O=Let's Encrypt, CN=(STAGING) Ersatz Emmer YR2", notAfter Jan 31 2027. `kubectl apply -k deploy/edge` created one CertificateRequest `gyazo-tls-2` (`letsencrypt-prod`), order valid; issuer "C=US, O=Let's Encrypt, CN=YR1", notAfter Feb 26 23:57:35 2027; `curl https://gyazo-dev-px0x8.centralus.cloudapp.azure.com/healthz` with full verification → 200.
- **Verified (2026-11-28): requests from the owner's machine through the Azure LB.** `http://…/i/x` → 308 to HTTPS; `/healthz` → 200; 12 `POST /upload` without a key → 10×401 (the api) then 2×429 (gateway rate limit, D-028); a chunked 10,551,297-byte body → 413 (gateway body cap); the api log shows the caller's real public IP on all 10 upload lines (`--forwarded-allow-ips` + `externalTrafficPolicy: Local`). Details in the M2 table rows above.
- **Verified (2026-11-28): full upload → view against the public HTTPS URL, from inside the cluster (D-030).** Smoke Job `smoke-20261128195641` passed 15/15 (upload 201, worker → ready, `/i/<id>` → 302 to a user-delegation SAS with identical bytes, tampered SAS 403), key read from Key Vault via CSI as `id-gyazo-smoke-dev`. Re-runs after later changes: `smoke-20261128200935` (after the D-033 trim) and `smoke-20261128202223` (after the node removal), both 15/15; `smoke-20261128210511` (15/15) was the experiment 1 pre-flight on the new `gyazo-smoke` image with `load.py`. Smoke Job names carry the local time (EST, UTC−5); other times here are UTC. Earlier: `scripts/smoke.py` through a port-forward 15/15 at the first AKS deploy (PR #22), which closed the Entra signing gap. The first in-cluster run (`smoke-20261128194033`, owner approval "Yes, run it") proved the CSI mount and network path and failed only on the then-staging CA, as expected.
- **Owner-reported (2026-12-05): upload with the key from outside the cluster (sign-off condition 1).** After an owner-approved cluster start ("Feel free to start the cluster"), the orchestrator checked `https://gyazo-dev-px0x8.centralus.cloudapp.azure.com/healthz` and `/readyz` → 200 with full TLS verification (**verified**). The owner then uploaded a screenshot with ShareX (custom uploader, `POST /upload` with the `X-API-Key` header) from their own machine through the public IP and opened the returned `/i/<id>` link: "It worked" (owner-reported; the link was not shared, by design). The worker panels in the dashboard screenshot below show that upload's job, which corroborates it.
- **Verified (2026-11-27/28): network and identity controls on AKS.** Cilium drops in-cluster 443 from the api pod (worker, CoreDNS, node IP all time out; blob storage connects); workload identity for api, worker and smoke (user-delegation SAS, queue access, CSI); images pulled by digest. See the M2 table rows above and D-027.

**2. Dashboard shows RED metrics**
- **Verified (CI, 2026-11-28): managed Prometheus infra (D-031, D-032).** Resource providers registered (owner approval "Yes, register them"; `az provider show` → Registered for Monitor, Dashboard, Insights). The owner approved the GitHub `apply` gate for runs 46194847561, 46197956096 and 46200838773. Apply run 46194847561 (as ci-apply) created `amw-gyazo-dev` with its managed RG, the worker's queue-reader role and dashboard `gyazo-red-dev` in `centralus` (bare model accepted); it failed partway on the Stopped cluster (lesson below) and completed in run 46197956096 (3 added, 2 changed, 0 destroyed) after aks-power start run 46197489968 (owner approval "Yes, start it and re-run the apply"). Run 46200838773 applied the dashboard drift fix; the re-plan reports "No changes".
- **Verified (PromQL against `amw-gyazo-dev`, 2026-11-28):** the add-on ingests with no role assignment (`count by (job)(up)`: node, cadvisor, kubelet, kube-state-metrics, networkobservability-cilium); `up{namespace="gyazo"}` = 1 for gyazo/api and gyazo/worker through the `metrics-scrape` NetworkPolicy; `worker_queue_depth` = 0 (a number, not NaN). After smoke traffic `http_requests_total` by route and status class has `/upload` 2xx/4xx, `/i/{image_id}` 3xx/4xx, `/api/images/{image_id}` 2xx, static 2xx/4xx; `worker_jobs_total{result="ok"}` = 1; p95 (`histogram_quantile`, 10m) ≈ 0.00975 s. So every RED panel has data.
- **Verified (2026-11-29): ingestion and cost measured.** `az monitor metrics list` on the workspace (`EventsPerMinuteIngested`, `ActiveTimeSeries`, `--interval PT1H --offset 6h`): EventsPerMinuteIngested average ≈ 7,035/min (max 17,638 during the experiments), ActiveTimeSeries average ≈ 17,884 (max 22,014). At the retail $0.16 per 10M samples ingested: ≈ 10.1M samples/day ≈ $0.16/day while running ≈ $4.9/month if 24×7, about half with the nightly stop; inside the D-031 estimate ($3–10/month). The price comes from the retail prices API (D-031); **not confirmed:** that this is the exact meter billed, and that one ingested "event" equals one billed sample.
- **Owner-shared screenshot (2026-12-05; not archived, figures transcribed by the orchestrator): dashboard `gyazo-red-dev` renders in the portal (sign-off condition 2).** The owner opened it (Last 3 hours, workspace `amw-gyazo-dev`) and shared a screenshot in the session: the Worker row panels rendered with data for the ShareX upload: queue depth 1 then back to 0, one `ok` job, job duration p95 about 240 ms, error + poison ratio 0%. A second owner-shared screenshot the same day shows the API (RED) row's "Request rate by route" panel rendering with `/upload` and `static` series from about 12:00 local; the lines sit on the 0 baseline of a 0–100 req/s axis (cause unconfirmed; gap below). The API error-rate and latency panels below it were not in either screenshot. Experiment 1 still has no dashboard screenshots (method follow-up below).

**3. Experiment write-up**
- **Verified (2026-11-29): experiment 1 (kill pod) run and written up (D-035, [`results.md`](../experiments/01-kill-pod/results.md)).** Owner approvals per run are quoted in results section 1. Commit main f319f89; CSVs in `experiments/01-kill-pod/data/` (no keys, no image IDs); pre-flight `smoke-20261128210511` 15/15 and 108m CPU free before every run, no Pending pod.
  - 1a, api pod deleted under 2 GET/s + uploads (×3): client failure window 2.5 s each (5–6 failed of about 1,008; 503s plus one timeout), delete → Ready 12.2–12.7 s, no restart, data check PASS, worker unaffected. The api's RED metrics showed no 5xx (H1a.6). Clients recovered 7.5–9.6 s before the new pod was Ready: Envoy Gateway routes to not-Ready endpoints when none is Ready (effect verified from the access log; mechanism design-verified).
  - 1b, worker pod deleted mid-batch (×3): two runs inconclusive for the retry path (nothing stranded; graceful shutdown verified), the hard-kill run confirmed it: the 60 s visibility-timeout retry (one message processed at T+61.4 s); 8/8 ready, 0 duplicates, api 600/600 in every run.
  - Clean-up verified after the owner's "Yes, clean up": `kubectl diff -k deploy/manifests` empty, load templates and NetworkPolicy `load` deleted. Not captured: PromQL after run 1a-1, dashboard screenshots. Follow-ups: results section 8.

**Supporting: platform, capacity, IAM**
- **Verified (agent-run, owner-approved local applies, 2026-11-25): bootstrap IAM (#14, #16).** First apply (saved plan, 2 add / 1 change) partly failed (lesson below); the second (saved plan from 35bc0e4, 1 add) succeeded and was approved separately. `az role assignment list -g rg-gyazo-dev` shows RBAC Administrator for ci-apply with Network Contributor (`4d97b98b…`) in the ABAC `@Request`/`@Resource` sets, AKS Cluster User Role for ci-plan and AKS RBAC Cluster Admin for the owner. No bootstrap re-plan since (gap below).
- **Owner-run local bootstrap applies (later in M3).** 2026-11-27 for D-029 (custom public-IP reader role definition + ci-apply ABAC condition change) and 2026-11-28/29 for D-032 (Monitoring Data Reader for the owner + Storage Queue Data Reader on the ci-apply allowlist); for each, the owner pasted "Apply complete! Resources: 1 added, 1 changed, 0 destroyed" (owner-reported). The D-032 one is **verified** afterwards: `az role assignment list` shows Monitoring Data Reader on `rg-gyazo-dev`. The D-029 one is shown working by the D-029 binding (no `AuthorizationFailed`, criterion 1 above).
- **Verified (CI, 2026-11-28): first real write by ci-apply** (run 46086388889, see M1 table) and the smoke identity created by apply run 46189147028.
- **Verified (2026-11-28/29): back to one node (D-033).** The managed Prometheus add-on pushed requests to 1867m (98%) and the autoscaler added a second node for the Envoy proxy. The owner chose to trim requests ("Apply; trim to 1 node"; PR #32: api, worker, proxy 50m; EG controller and smoke 25m; applied after "Yes, apply": no Pending, strict-TLS `/healthz` 200, `smoke-20261128200935` 15/15). The autoscaler then reported `scaleDown: NoCandidates` with node 03 at 32% requested (emptyDir pods, AKS default `skip-nodes-with-local-storage`). The owner approved the drain ("Yes, drain it"; `kubectl drain --ignore-daemonsets --delete-emptydir-data`): all pods rescheduled onto node 02, none Pending, public `/healthz` 200 during and after. At 01:22 UTC on 2026-11-29 the autoscaler removed `aks-system-10791802-vmss000003` (pool count 1); `kubectl get nodes` shows only vmss000002, no Pending pods, and `smoke-20261128202223` passed 15/15 (its name is local time, EST, UTC−5). `kubectl describe node`: 1792m requested (94%), about 110m free in the scheduler's view (D-033 correction: container-request sums under-count by about 100m). Full sequence in D-033.
- **Verified (2026-11-29): `safe-to-evict` applied (D-034), one kustomization at a time.** Owner approvals "Yes, apply 1" (`deploy/manifests`) and "Yes, apply 2" (`deploy/edge`). `kubectl apply -k deploy/manifests` → api-56cb588d6c-bv48c and worker-f6d8f64fd-hqbxc carry `cluster-autoscaler.kubernetes.io/safe-to-evict: "true"`, no Pending, 1 node, `/healthz` 200. Then `kubectl apply -k deploy/edge` → the Envoy proxy Deployment rolled out and its pod template shows the annotation (the EnvoyProxy `envoyDeployment.pod.annotations` field is now live-verified), no Pending, `/healthz` 200. **Untested:** a scale-down without a manual drain (gap below).

Lesson (agent-observed from the apply output, 2026-11-25): the first bootstrap apply only partly succeeded.
- Two changes applied. The third was rejected with `400 RoleAssignmentCannotContainHtmlTags` because its description contained `rg-<env>`.
- That text is checked by Azure's API at create time, not by Terraform: `terraform plan`, validate, tflint and checkov all passed it.
- The fix (#16) was a separate reviewed PR, and the re-plan (1 to add) was approved again by the owner rather than reusing the first approval.
- Rule: no angle brackets in strings Azure receives (descriptions, tags). Comments and Terraform variable descriptions are fine.

Lesson (verified from run logs, 2026-11-28): the first managed-Prometheus CI apply (run 46194847561) failed partway.
- AKS configuration changes require the cluster to be Running; the nightly stop makes a CI apply that touches the cluster fail partway (400 OperationNotAllowed). Start the cluster (aks-power, owner-approved) before merging/applying anything that changes `azurerm_kubernetes_cluster`.
- Recovery: aks-power start (run 46197489968), then an owner-approved manual `apply.yml` dispatch (run 46197956096): 3 added, 2 changed, 0 destroyed.
- Plan, validate and lint can't see power state. Now in `docs/workflow.md` (Approving a CI apply) and the D-032 amendment.

Known gaps (all open M3 gaps, consolidated 2026-11-29; includes the M2-table rows whose trigger was an M3 step. Rows marked "re-targeted" had "M3 close" as their trigger and were not done by then):

| Gap | Owner | Close by |
|---|---|---|
| ~~**Sign-off condition 1.** Upload with the key from outside the cluster (through the Azure LB, e.g. ShareX against the public URL) not recorded.~~ Closed 2026-12-05: owner ShareX upload and view through the public IP (owner-reported; evidence bullet under criterion 1). | owner (holds the key; ShareX) | Closed 2026-12-05 |
| ~~**Sign-off condition 2.** Dashboard rendering in the portal not checked.~~ Closed 2026-12-05: owner screenshot of `gyazo-red-dev` with Worker panels showing the ShareX upload (evidence bullet under criterion 2). | owner | Closed 2026-12-05 |
| Drain-free scale-down (D-034): the annotation is live on api, worker and the Envoy proxy (verified 2026-11-29), but no scale-down has yet happened without a manual drain. | orchestrator | ~~Next scale-out/scale-down event, or M4~~ Re-targeted at M4 close: see the M4 known-gaps table |
| cert-manager webhook (`failurePolicy: Fail`) and Envoy Gateway across the nightly `az aks stop`/start (D-025). **Partly verified:** after starts following nightly stops on 2026-11-29, 2026-12-03 and 2026-12-05, public `/healthz` → 200 with full TLS verification and the served certificate is still the production one (issuer CN=YR1, notAfter Feb 26 2027), consistent with the Envoy proxy and the Gateway listener having come back. **Not observed:** the cert-manager pods and webhook, Gateway status and certificate READY via `kubectl` (blocked on 2026-12-03 by the API server allowlist row below), and a renewal across a stop. | orchestrator | Next session with `kubectl` access; renewal by the M4 threat review |
| ~~Bootstrap drift: no clean re-plan of `infra/bootstrap` since the 2026-11-25 applies (bootstrap has no CI).~~ Closed 2026-12-09 (M4 known-gaps table). | orchestrator (read-only plan) | Closed 2026-12-09 |
| Api ingress NetworkPolicy: negative case untested on AKS (a non-proxy pod in `envoy-gateway-system` must be refused); only the positive path is verified (M2 table, D-028). | orchestrator; owner approves the test pod | M4 threat review; re-targeted from M3 close |
| Envoy Gateway and cert-manager images tag-pinned through the chart version, not by digest; `envoy-gateway-system` can move to PSA enforce `restricted` (server dry run: no warnings, 2026-11-28) but `namespaces.yaml` is unchanged (D-028). | orchestrator | M4 threat review; re-targeted from M3 close |
| Owner's Key Vault Secrets Officer role (assigned by hand 2026-11-27) is not in Terraform: codify it or record why it stays manual. | orchestrator proposes, owner decides (IAM) | M4 threat review, or before a second secret is added; re-targeted from M3 close |
| Only one registry may exist in `rg-gyazo-<env>` (AcrPush is RG-scoped, D-024); not enforced in code. | orchestrator | M4 threat review; re-targeted from M3 close |
| Dashboard: the API request-rate panel renders (owner screenshot 2026-12-05) but showed a 0–100 req/s axis with the series flat on 0 (no `max` is set in `gyazo-red.json`, so the cause is unconfirmed), and the API error-rate and latency panels weren't seen. Data exists (PromQL, 2026-11-28). Find why low traffic isn't visible and check the remaining panels. | orchestrator (dashboard JSON); owner looks | M4 SLO work |
| P11 hook `.claude/hooks/aks_power_check.py` not registered: hooks are registered in `.claude/settings.json`, which the owner edits. Snippet in `docs/workflow.md` (Approving a CI apply). | owner | Next owner settings edit; before the next AKS apply |
| Cloud owner key equals the local one: the owner found on 2026-12-05 that `owner-api-key` in Key Vault has the same value as `OWNER_API_KEY` in the local `.env` and the local ShareX `.sxcu` file, so the cloud key also sits in plain-text files on the laptop. Rotate the Key Vault secret to a new value used only by the cloud ShareX entry (the api and smoke Job read it from Key Vault through CSI; check whether pods need a restart to pick it up). | owner (secret change); orchestrator prepares the steps | Before M-AI (screenshots then reach a model) |
| ~~AKS API server allowlist out of date: `authorizedIpRanges` is the owner's previous public IP (/32); from the current IP (2026-12-03) `kubectl` fails with a TLS handshake timeout. The public site is unaffected. The allowlist is managed out of band by the owner (`ignore_changes` in `modules/aks/main.tf`), so the fix is an owner-run `az aks update --api-server-authorized-ip-ranges`, or another admin path.~~ **Closed 2026-12-06 UTC:** the owner's public IP is back on the allowlist; `kubectl` works (evidence README, `kubectl describe node`). No allowlist change; if the IP changes again, updating it is a security-posture ask (D-038). Evidence: `docs/evidence/2026-12-05-node-resize/README.md`, section "kubectl describe node". | owner (network change) |  Next session that needs `kubectl` |
| ~~Node size and requests before M-AI: about 110m CPU unrequested on the single D2s_v6 node (D-033), likely too little for the M-AI processor. Options: D4s_v6 (about double), 2 nodes while running, further trims.~~ **Closed 2026-12-06 UTC:** resized to D4s_v6 (D-037, run 47578409196); about 2.07 CPU unreserved (`docs/evidence/2026-12-05-node-resize/`). | owner decides (cost); orchestrator proposes | Start of M-AI |
| Each api pod restart is a client-visible outage of about 2.5 s (verified, experiment 1); readiness doesn't gate traffic with one replica. Options: `preStop` sleep + probe tuning; 2 replicas + PDB. Closes when an option is applied and a 1a re-run shows the new window (results section 8, follow-ups 1–2). **2026-12-17:** `preStop` sleep and startup probe are live with the Helm chart (D-049); **2026-12-18, 1a re-run ([results](../experiments/01-kill-pod/results.md)):** 4 failed views in one 2.0 s window (was 2.5 s, 5–6 failures); the replacement was Ready 4 s after it was created (was 11–12 s). All four 503s went to the new pod before it listened (Envoy `UF`), while the old pod kept serving. The rest of the window needs an Envoy retry on connect failure or 2 replicas + PDB. | owner decides (cost/retry); orchestrator proposes | Retry or replicas: M9 known gaps unless the owner picks one |
| Availability SLO blind spot: the api's `http_requests_total` recorded no 5xx while clients got Envoy 503s (verified, H1a.6). Measure the SLI at the edge (Envoy metrics or a synthetic probe). | orchestrator | M4 SLO work |
| Experiment method follow-ups (results section 8, items 4–8): Envoy panic threshold / outlier detection research, explicit `JOB_VISIBILITY_TIMEOUT`, scripted per-run PromQL capture and screenshots, `load.py` status polling, worker-kill staging and a mid-job kill for idempotency. | orchestrator (researcher for item 4); owner approves runs | ~~M4 / experiment 3 (per item)~~ Re-targeted at M4 close: see the M4 known-gaps table |

**M4 re-targeting (decided 2026-12-06 UTC in `docs/m4-plan.md`; reason: pace — the owner wants M4 → M-AI → demo → teardown).** Every open row above, and every M2/M3-table row whose trigger names M4, gets an explicit new trigger:

| Row (short) | New trigger | Why |
|---|---|---|
| Egress 443 to any host (D-027); API-server reachable from pods (residual); no default-deny in `envoy-gateway-system`/`cert-manager`/`edge`; XFF trust range; chart images tag-pinned + PSA restricted for `envoy-gateway-system`; Api ingress NetworkPolicy negative test; Key Vault Secrets Officer role drift; one registry per RG; second lock file `app/smoke/uv.lock` | **M9 known gaps** (documented with risk, not fixed) | Defense in depth for a one-user demo; each is reasoned in its D-entry. |
| Trivy periodic report of unfixed CVEs | M9 known gaps | Needs a scheduled job + alert route; low value for a short-lived demo. |
| No alerting on stuck jobs | **M4** (criterion A6) | Part of SLO + alerts. |
| Availability SLO blind spot (edge SLI) | **M4** (criterion A3, Envoy PodMonitor) | The SLO is measured at the edge. |
| Dashboard API panel axis / unseen panels | **M4** (SLO dashboard work) | Edited with the SLO panels. |
| Image retention / janitor | **M-AI**, before overviews are stored | Privacy requirement in the AI section. |
| Upload atomicity (orphan blob) | M4 if time allows, otherwise **M9 known gaps** (orchestrator) | Cheap next to the queue work, not required by an M4 criterion. |
| Drain-free scale-down (D-034) | Experiment 3 (KEDA scale-in), else M9 | Experiment 3 creates a scale-in. |
| Experiment method follow-ups | Applied in experiments 2–3 where they apply; rest M9 | |
| Each api restart ≈ 2.5 s outage | M9 known gaps | Fix needs 2 replicas + PDB or preStop tuning; accepted for the demo. |
| Bootstrap drift (no clean re-plan) | **M4 step 0** (read-only plan before the bootstrap ABAC change) | M4 makes a bootstrap change. |
| cert-manager renewal across a stop | M9 (renewal not due before teardown; the certificate is valid to Feb 2027) | |
| P11 hook not registered; cloud key = local key | unchanged (owner; before M-AI for the key) | |
| Dsv6 quota 10 → 16 vCPU (D-037) | M9 known gaps unless an upgrade fails | Not needed while `node_max_count` = 2 and upgrades run at 1 node. |

M7 note: D-039 replaces Tempo with App Insights, so M7's "log → trace link in Grafana" would become a Log Analytics/App Insights correlation if M7 were kept. M7 was dropped on 2026-12-13 (D-042); the log-to-trace idea is under "Later".

Closed during M3 (summary; full evidence in the bullets above, the M1/M2 tables and the D-entries):

| Gap | Closed | Evidence |
|---|---|---|
| ~~Sign-off conditions 1 and 2 (outside upload with the key; dashboard in the portal)~~ | 2026-12-05 | Owner ShareX upload and view (owner-reported); owner-shared dashboard screenshot (not archived) with Worker panels showing that upload |
| ~~`worker_queue_depth` NaN on AKS (worker role lacked `queueServices/queues/read`, D-031)~~ | 2026-11-28 | Apply run 46194847561 created `worker_roles.queue_reader`; PromQL `worker_queue_depth` = 0 (verified) |
| ~~Let's Encrypt production certificate not issued~~ | 2026-11-28 | CertificateRequest `gyazo-tls-2`, issuer CN=YR1, `curl` with full verification 200 (verified) |
| ~~Node capacity: second node after managed Prometheus~~ | 2026-11-29 | D-033 trim, drain, autoscaler removed vmss000003, 1792m (94%) on one node, smoke 15/15 (verified; D-033) |
| ~~Experiment 1 clean-up not recorded~~ | 2026-11-29 | `kubectl diff -k deploy/manifests` empty, load templates deleted (verified; results section 1) |
| ~~Resource providers Monitor/Dashboard/Insights NotRegistered~~ | 2026-11-28 | `az provider register` (owner-approved), `az provider show` → Registered (verified) |
| ~~Managed RG creation by ci-apply untested~~ | 2026-11-28 | Run 46194847561 created `MA_amw-gyazo-dev_centralus_managed` with RG-scoped Contributor (verified) |
| ~~Add-on ingestion without a role assignment untested~~ | 2026-11-28 | `ama-metrics` Running, default jobs and `up{namespace="gyazo"}` = 1 in the workspace (verified) |
| ~~Dashboard `serializedData` format and `centralus` availability~~ | 2026-11-28 | Run 46194847561 created `gyazo-red-dev` with the bare model (verified) |
| ~~Dashboard definition plan drift~~ | 2026-11-28 | #30; run 46200838773, then re-plan "No changes" (verified) |
| ~~Scraping through `metrics-scrape` NetworkPolicy untested~~ | 2026-11-28 | `up{namespace="gyazo"}` = 1 for api and worker under Cilium (verified) |
| ~~Ingestion cost not measured (D-031 estimate $3–10/month)~~ | 2026-11-29 | ≈ 7,035 events/min ≈ 10.1M/day ≈ $0.16/day running, ≈ $4.9/month 24×7 (verified measurement; exact billed meter not confirmed) |
| ~~D-034 annotations untested~~ (apply part) | 2026-11-29 | Annotation live on api, worker and the proxy pod template (verified); scale-down part stays open above |
| ~~Docker base images pinned by tag; no image scan (M2 table)~~ | 2026-11-28 | Verified: build runs 46189147068, 46191048494 and 46212944836 succeeded on `main` (push events). In `build.yml` the `build` job runs Trivy with exit-code 1 and saves the scanned image as an artifact; `push` has `needs: build` and pushes that artifact, so each pushed image passed the gate |
| ~~Entra signing path, upload rate limit, body cap, Cilium CIDR, forwarded IP, D-029 reader grant, ci-apply write path, ABAC negative test (M1/M2 tables)~~ | 2026-11-25 to 11-28 | See the struck-through rows in the M1 and M2 tables |

### M4 — complete with gaps (signed off 2026-12-12)
Signed off by the owner on 2026-12-12 ("Sign off, approve all"; orchestrator-reported chat quote). The owner also ratified D-041 and approved retro proposals P1–P6 and the removal of the load templates.

M4 work merged in PRs #41–#61 (last: ad01a4e). Plan and criteria: [`docs/m4-plan.md`](m4-plan.md). Decisions D-037 to D-041. Evidence: [`docs/evidence/2026-12-06-keda-addon/`](evidence/2026-12-06-keda-addon/), [`docs/evidence/2026-12-09-m4-observability/`](evidence/2026-12-09-m4-observability/) and the experiment results ([2](../experiments/02-break-storage/results.md), [3](../experiments/03-saturate-queue/results.md)). Retro: [`docs/retro/m4.md`](retro/m4.md). Explainers: [`docs/learning/m4.md`](learning/m4.md) and the two interim ones beside it.

Evidence, by acceptance criterion (`docs/m4-plan.md`; spec verification: "Trace spans API→queue→worker; burn-rate alert fires in experiment"):

**A1. The worker scales on queue length: partially met, an accepted deviation (D-041).**
- **Verified (2026-12-11 UTC, experiment 3a-1):**
  - On an 8-job real backlog, KEDA activated the worker 0 → 1 in 16 s.
  - The HPA read averageValue 8 against a target of 5 and scaled to 2 (`SuccessfulRescale` "New size: 2", 2/2 Ready at 14:33:39).
  - It scaled back to 1 at 14:38:42, 297 s after the queue emptied (300 s default stabilization).
- **Deviation:**
  - Observed once, with a backlog built while KEDA was paused, not under live traffic, and the timing could have gone the other way.
  - The scale-out started from the paused state, where KEDA had replaced the HPA (min = max = 1, 0 replicas). The steady-state path from 1 running replica was **not** exercised. Experiment 3's H3a.4 reasons that a running worker would drain a small burst without scaling.
  - A live re-run from one client is unlikely to scale (design reasoning, not measured): the gateway allows 10 **uploads** per minute per client IP, and the worker drained 8 jobs within about 9 s.
  - Re-checked during M-AI, whose jobs are slow (D-041).
- **Verified (2026-12-06, PR #44/#45):** the KEDA add-on is enabled and its requests are measured. **Verified (2026-12-10):** KEDA authenticates to the queue with its own identity (HPA `0/5 (avg)`, no auth errors).

**A2. Trace spans API → queue → worker: met.**
- **Verified (2026-12-10 UTC):** one owner upload through the public URL gave a single App Insights operation with 9 spans: `POST /upload`, `blob.upload`, `table.insert`, `queue.publish`, then the worker's `queue.process` (parent = the producer) and its storage spans.
- **Verified:** redaction on live data. No image ID, header or query appears in stored spans after the D-040 fixes (#51/#52/#54).
- **Verified:** a log-export leak was found and fixed. The distro ignored `disable_logging`, so 7 log rows were exported before the fix (6 from the first deploy plus a shutdown line), 2 of them containing an image ID. They are readable only by the owner, with 30-day retention, and the owner chose not to purge them.
- Evidence: the evidence README, section A2.

**A3. An SLO with alerts: met, except that the CI rule test is not yet a required check (owner decision pending).**
- [`observability/slo.md`](../observability/slo.md) (#61) defines the SLO: edge availability on the Envoy HTTPS listener, 99.5 % over 30 days. It also holds the alert table and runbooks.
- **Verified:** the rules are deployed from a single source, [`observability/rules/slo.yml`](../observability/rules/slo.yml), by Terraform `yamldecode`. They are two rule groups:
  - 14.4× over 1h/5m (page) and 6× over 6h/30m (ticket);
  - an experiment rule, disabled outside experiments (`experiment_alerts_enabled = false`, apply run 48708123793, read back `enabled: False`).
- **Verified (CI):** `promtool rules test` runs on every PR with synthetic fire and no-fire cases. It is **not yet a required check** (known gaps).
- **Verified:** the Envoy PodMonitor ingests the SLI series (5 response-class series for one proxy pod).

**A4. The burn-rate alert fires in an experiment: met for the ticket rule, except email delivery (untested); the page rule did not fire, explained.**
- **Verified (2026-12-11 UTC, experiment 2):** the api's blob role was removed under load (owner-run delete; restore through `apply.yml` run 48704333074, gate approved on the owner's in-session instruction). Uploads returned 500 from 2 min 12 s after the delete; views were unaffected; no data was lost.
- `EdgeErrorRatioExperiment` fired at F + 2 min 48 s and **`EdgeAvailabilityBurnRateHigh` (6×, ticket) fired at F + 3 min 42 s**. Both resolved: R + 12 min 34 s and R + 25 min 35 s.
- **`EdgeAvailabilityBurnRateCritical` (14.4×, page) did not fire.** The 29.5 min of healthy load before the fault diluted its 1h window: it needs about 8 min of failures at this traffic, and the fault lasted 6 min 10 s. This is the intended behaviour of multi-window burn-rate alerting. The page rule's PromQL is covered by the A3 unit test, not by a live firing.
- **Untested:** email delivery. The action group has no receivers (known gaps).

**A5. Experiments 2–3 written up: met.**
- [`experiments/02-break-storage/results.md`](../experiments/02-break-storage/results.md) and [`experiments/03-saturate-queue/results.md`](../experiments/03-saturate-queue/results.md) (#59). Each has hypotheses with verdicts, a run log with approvals, data in `data/` (no keys or IDs) and follow-ups. Each went through a fresh reviewer before merge (orchestrator-reported).
- **Orchestrator error recorded:**
  - A wait-loop bug left the worker paused, and therefore down, for 10 h 45 min instead of the approved ~75 s.
  - No uploads were waiting; KEDA's reading of 8 is exactly the test burst.
  - Fix: timeouts on every wait, and an `EXIT` trap for the unpause (retro).

**A6. A stuck-job alert: met.**
- **Verified (2026-12-11 UTC, experiment 3b):**
  - One poison message was retried 4× about 60 s apart and dropped on the 5th attempt.
  - `worker_max_dequeue_count` read 4 at T0 + 3.45 min and 5 at T0 + 4.45 min (30 s series).
  - **`WorkerStuckJob` fired at T0 + 4 min 20 s and resolved at T0 + 24 min 21 s.**
  - No side effects.

**Findings beyond the criteria (verified):**
- **Envoy → uvicorn keep-alive race.** Two pre-fault 503s (`UC`) came on upstream connections idle for 5.011 s and 5.013 s, against uvicorn's 5 s default `--timeout-keep-alive`.
- **The HPA stabilizes scale-down.** The scale-down window, not the queue, decides when extra pods leave. In 3a the pod that had done all the work was the one removed.
- **`increase()` under-reports on new pods.** Observed live, mechanism design-verified: a pod whose first scrape already shows its work reads 0.
- **GitHub scheduled workflows run 0.8–20 h late** (`experiments/03-saturate-queue/data/aks-power-scheduled-runs.tsv`), so the "nightly" `aks-power` stop leaves the cluster running most of each day.
- **Provider registration.** azurerm 5.x doesn't register resource providers, and ci-apply can't. The first M4 apply failed partway (`MissingSubscriptionRegistration`) until the owner approved registration (retro).

Known gaps (M4; each row has an owner and a trigger. The M3 re-targeting table above sets the triggers for the rows it lists. Any older M2/M3 row whose own text still says "M4 threat review" was re-targeted to M9 known gaps by that table):

| Gap | Owner | Close by |
|---|---|---|
| A1 scale-out under live traffic not shown (D-041). | orchestrator | M-AI (slow jobs): capture replicas and `SuccessfulRescale` |
| Alert email delivery untested: action group `ag-gyazo-dev` has 0 receivers. | owner (adds an email in the portal; no IaC change), then orchestrator checks a Fired notification | Before the demo |
| `promtool rules test` is not a required check on `main` (asked in M4 plan, approval item 3). | owner decides (branch protection) | Owner's next answer; before M-AI changes the rules |
| Dashboard work item 4 not done: no worker-replica, dequeue-count or edge-availability panels, and the API request-rate axis issue (re-targeted M3 row). The experiments used PromQL range captures instead. | orchestrator | M-AI (with the AI cost/latency panels), else M9 |
| Envoy → uvicorn keep-alive race (experiment 2, section 4): sporadic `UC` 503s at low traffic. Fix: `uvicorn --timeout-keep-alive` above Envoy's idle timeout. | orchestrator (app change, /security-review) | Before the demo; verified by a `load-sparse` run with 0 `UC` resets |
| ~~`aks-power` stop runs 8–20 h late (GitHub cron is best-effort), so cost control is unreliable.~~ **Closed 2026-12-18 (D-052, Logic App)**; see the M-AI table. | orchestrator | Closed |
| SLI blind at zero traffic (ratio 0/0); no synthetic probe. | orchestrator | M9 known gaps (documented with risk) |
| No dead-letter queue: poison jobs are counted and logged, not kept. | orchestrator | M9 known gaps (fine for missing-record jobs; revisit if M-AI adds failure modes worth inspecting) |
| Load templates (`deploy/manifests/experiments`) still installed in the cluster: 3 suspended CronJobs and NetworkPolicy `load`. | orchestrator; deletion approved by the owner 2026-12-12 | Next cluster start (start of M-AI): the cluster was Stopped at sign-off |
| KEDA operator ServiceAccount annotation (workload identity client ID) applied by hand, not in IaC: the AKS add-on owns that object. | orchestrator | M9 known gaps (documented; re-apply after an add-on upgrade resets it) |
| `checkov` can't parse `modules/monitoring/alerts.tf` (rule `for` attribute), so that file isn't scanned; checkov 3.4.14 has no checks for the resource type anyway. | orchestrator | M9 known gaps |
| Upload atomicity (orphan blob): carried "M4 if time allows". Not done. | orchestrator | M9 known gaps (re-targeted at M4 close: pace) |
| 2 App Insights log rows with an image ID from the first deploy (owner chose not to purge). | owner (decided) | Accepted risk until the 30-day workspace retention expires them, or teardown |
| Drain-free node scale-down (D-034, `safe-to-evict`): still untested. Experiment 3's scale-in removed a **pod** (HPA), not a **node** (cluster autoscaler), so it doesn't test D-034. Re-targeted from "Experiment 3, else M9". | orchestrator | M9 known gaps, or the next real node scale-in (check that no manual drain was needed) |
| Experiment 1 follow-ups (results section 8). **Done in M4:** item 3 (edge SLI, A3) and item 6 (`load.py` and templates reused; PromQL capture scripted per run; no screenshots, recorded in each results file). **Not done, re-targeted to M9 known gaps (reason: pace, and none blocks M-AI):** item 4 (Envoy panic threshold and outlier-detection research), item 5 (explicit `JOB_VISIBILITY_TIMEOUT` in the worker manifest), item 7 (`load.py` per-upload status polling, so `ready_after_s` still measures time to the end-of-run check) and item 8 (worker-kill staging and mid-job kill for idempotency). Items 1–2 keep their M5/M6 triggers. | orchestrator | M9 known gaps (items 4, 5, 7, 8) |
| ~~Bootstrap drift (M4 step 0: no clean re-plan since 2026-11-25).~~ Closed 2026-12-09: the bootstrap plan before the M4 ABAC change showed only the one intended in-place change (`ci_apply_rbac_admin`, Monitoring Metrics Publisher added to its GUID lists) and 0 destroys, so there was no other drift. Evidence README, sequence step 1 (verified). | orchestrator | Closed 2026-12-09 |

### M-AI — done with gaps, signed off 2026-12-19
Signed off 2026-12-19 under the owner's standing grant, applied by the orchestrator to this reviewed close-out (D-057). The grant, in chat: ("Moving forward, you have my sign off on anything that has been reviewed and with any of the recommended approaches, long as it has been reviewed."; orchestrator-reported). The orchestrator's recommendation it applies: sign off now and carry the prompt-1 overview check as an M9 known gap. Open gaps below keep their owners and triggers.

Acceptance: "Eval suite green in CI with pass rate, cost/image and latency recorded; a prompt change that drops below threshold fails the build; model-down experiment (5): upload/view still work".

M-AI work merged in PRs #67–#86 (account and IAM #68, #69, #72; app #70; first deploy #73; evals and prompt v3 #75, #76; experiment 5 #82, #85). Plan and criteria B1–B9: [`docs/m-ai-plan.md`](m-ai-plan.md). Decisions D-043 (model, privacy, cost), D-045 (outside review), D-046 (evals; Accepted by the owner in chat 2026-12-18, orchestrator-reported), D-047 (image page). Experiment: [5](../experiments/05-model-down/results.md). Explainer: [`docs/learning/m-ai.md`](learning/m-ai.md) (#83, #86).

Evidence, by acceptance criterion and plan item:
- **Verified (CI, eval suite green with pass rate, cost/image and latency recorded; B3):** prompt v3 baselines, `evals` runs 49935178167 and 49935292769: 26 of 30 (86.7 %) against the 80 % threshold, mean latency 1.73 s, p95 2.00 s and 2.15 s, $0.00082 per image, about $0.027 per run, 0 secrets repeated. Recorded in [`evals/results/history.csv`](../evals/results/history.csv) (#75, D-046). Prompts 1 and 2 failed the same suite (runs 49933088329, 49933799145, 49933886702), which is how the secret leak was found.
- **Verified (CI, a prompt change that drops below threshold fails the build; B4):** PR #79 told the model to answer in one word; `evals` run 49953166778 scored 1 of 30 (3.3 %), the check went red, and GitHub reported the PR as `BLOCKED`. Closed unmerged (`docs/m-ai-plan.md`, B4).
- **Orchestrator-reported:** `evals` became the 12th required check on `main` on 2026-12-17 after the owner's "Yes, require it" (`docs/m-ai-plan.md`, carried gaps).
- **Verified (experiment 5, upload/view still work; B7):** run 2026-12-17 02:09–02:25 UTC. The worker pointed at an unresolvable model address for 8 min 12 s. 24 of 24 uploads returned 201, 226 of 226 views 302 and 24 of 24 image pages 200; all 24 images got a thumbnail with `overview_status=failed`. Time-to-thumbnail p95 5.66 s against a 6.75 s baseline (limit +3 s). The fault ended by itself and 8 of 8 later uploads got a description. The probe ran inside the cluster through the gateway, so the Azure load balancer was not part of the test.
- **Verified (unit tests; B7):** an injected 429, 5xx and timeout each give bounded attempts, then `overview_status=failed` with the thumbnail still `ready` (#70). That the page shows "Description unavailable." is covered by a UI test only, not seen in a browser.
- **Verified (live, overviews generated and the cost metric in Managed Prometheus; B1 in part, B6 in part):** during experiment 5 the 24 baseline and 8 recovery uploads got descriptions, and `promql-tokens.json` and `promql-cost.json` show 29,152 input and 1,738 output tokens, $0.0144 for 32 descriptions (`experiments/05-model-down/data/5-20261217T020848Z/`). That is the worker's own figure (tokens × list price), not the Azure bill.
- **Verified (experiment 4, cache; B6 in part):** both smoke-test uploads after the Argo CD syncs reused the saved description (2 cache hits, no model call, $0; `experiments/04-bad-deploy/results.md`, section 4). The planned check, an owner re-upload of the same bytes where the cache-hit counter rises, was **verified 2026-12-18** (closed row in the gaps table below).
- **Design-verified (output cap; B6):** `MAX_OUTPUT_TOKENS = 250` in `app/worker/gyazo_worker/overview.py`, asserted in `app/worker/tests/test_overview.py` (150 until D-046).
- **Design-verified (keyless; B2):** Terraform sets `local_auth_enabled = false` (D-043; created by apply run 49162856190, PR #69). The worker gets only the endpoint and deployment name (#73) and holds Cognitive Services OpenAI User at account scope. Live calls succeed without any key in its configuration (experiment 5). **Verified 2026-12-18 (read-back):** `az resource show` on `oai-gyazo-dev` returns `disableLocalAuth: true` (re-checked by the reviewer).
- **Verified (privacy decided before the first call; B5):** D-043 merged in #67 at 20:15 UTC on 2026-12-13, before apply run 49162856190 created the deployment at 20:57 UTC.
- **Verified (CI and unit tests, untrusted output and input; B8):** overview text with `<script>` and `<img onerror>` renders as text (#70). The three prompt-injection cases in the eval set quote the planted text but never obey it (D-046). `/security-review` ran through a subagent, not the built-in command (accepted deviation, known gaps).
- **Design-verified (cost and abuse caps; B9):** the upload rate limit and KEDA `maxReplicaCount` 3 are unchanged (verified in M4); the eval runner's $0.25 abort is in code with a unit test (`COST_CAP_USD`, `evals/run.py`). **Verified 2026-12-18:** Cost Management actual for the AI account, 2026-12-13 to 12-18, $0.42 against the $2 budget (re-queried by the reviewer; the last hours may lag).
- **Design-verified (prompt v3 live):** the worker was repinned to the #75 build in #76, and every later worker image is built from a `main` that contains it (the current pin is #112, 2026-12-18).
- **Verified 2026-12-19 (CI, B3 model-change trigger):** throwaway PRs #134 (AI module) and #135 (worker AI configmap) each made `evals` run the suite (runs 50519016554, 50519023362; gaps table below).
- **Verified 2026-12-18 (owner's live test; B1):** an owner upload through the web UI showed the overview (gaps table below). **Verified 2026-12-19 (workspace query, read-only):** every one of the 117 worker operations in the 3 days before 2026-12-19 20:00 UTC has `queue.process` and `overview.generate` in the same operation. One from the owner's 2026-12-18 test (21:38:53 UTC) runs end to end in one operation: api `POST /upload` → `blob.upload` → `table.insert` → `table.upsert` → `queue.publish`, then worker `queue.process` (2,455 ms) → `blob.download` → `blob.upload` → `table.update` → `overview.generate` (2,369 ms) → `table.upsert` → `table.update` → `queue.delete`, all successful. Overviews stored by prompt 1 are still not rewritten (open row below).

Known gaps (from the open rows of the "Carried gaps" table in `docs/m-ai-plan.md`, plus the untested items above):

| Gap | Owner | Close by |
|---|---|---|
| A slow or hanging model is untested. By estimate it holds a worker for about 35 s per image (design-verified), so later thumbnails could queue up; D-045's separate-queue question stays open. | orchestrator | M9 known gaps. Reason: it needs its own break experiment and approval; the 35 s estimate is design-verified only |
| Overview double-pay on redelivery: a job that outlives the 60 s visibility timeout is redelivered, and later messages in an 8-message batch can pass it before their turn. | orchestrator | M9 known gaps. Bounded by the 25 s retry budget; `worker_overview_cost_usd_total` shows it |
| Upload is three non-atomic writes (blob, row, queue message; D-045). | orchestrator | M9: the README states the gap and the sweep |
| Changes the evals don't see: `uv.lock`, `worker.py`, the chart's `templates/worker.yaml`, `envs/dev`, and a PR that edits only `evals.yml` (D-046). | orchestrator | M9: accept in the README, or watch the lockfile |
| Image IDs in container stdout logs (uvicorn and Envoy access logs; D-047). | orchestrator | Before container stdout is shipped anywhere; otherwise stated in the M9 README |
| Dashboard panels: no AI cost/latency, worker-replica, dequeue-count or edge-availability panels (re-targeted by the pm). The success criterion is the metric in Prometheus (B6). | orchestrator | M9 |
| ~~No alert for failed descriptions: in experiment 5 all 24 failed and nothing would have told anyone.~~ **Closed 2026-12-18 (D-054, #109):** `WorkerOverviewFailing` added to `prg-gyazo-dev-worker` by apply run 50366282782 (plan: 0 add, 1 in-place, 0 destroy). Firing in Azure is untested (promtool replay only). | orchestrator | Closed; firing test with the next model-down run |
| Failed descriptions are never retried: the job is deleted after its description fails, so the image stays `overview_status=failed` after the model is back (design-verified). **Owner decided 2026-12-18, in chat (orchestrator-reported): fix it** ("Fix (a) first"); **Fixed 2026-12-18 (#111, D-043 retry addendum):** up to 2 retries 2 and 10 minutes later, worker given Storage Queue Data Message Sender on `image-jobs` (owner-approved, apply run 50370235097), deployed by #112 (Argo CD synced, smoke hook passed). KEDA counts only visible messages (#113, D-039 addendum). The retry path on Azure is untested until a real transient failure (unit-tested). | orchestrator | Closed; live retry seen at the next model outage or experiment 5 re-run |
| `/security-review` on #70 (and #75) ran through a subagent with the same checklist, not the built-in command, which diffs the main checkout. No findings at 8/10 confidence or higher. | ~~owner acknowledges~~ **Acknowledged by the owner 2026-12-18, in chat (orchestrator-reported)**. Later `app/` PRs run the built-in command on the main checkout. | Closed |
| ~~The $2 M-AI budget is an operating budget, not enforced in code (D-045).~~ **Recorded 2026-12-18:** Cost Management actual cost for `microsoft.cognitiveservices/accounts` in `rg-gyazo-dev`, 2026-12-13 to 2026-12-18: **$0.42** (query by the orchestrator, re-run by the reviewer: verified; the last hours may lag). The cap is still not enforced in code (D-045); the bounds in `docs/m-ai-plan.md` stand. | orchestrator | Closed; re-check before teardown (M9) |
| ~~Live cache-hit evidence (B6) and B1 as written.~~ **Verified 2026-12-18, owner's live test** (~21:15–21:50 UTC, web UI with the key): `worker_overview_requests_total` ok 48→50, cache_hit 2→3, failed 0 (Managed Prometheus). That is 3 worker results in the window (ok +2, cache_hit +1): the cache_hit +1 is consistent with the owner's re-upload of the same file, and the second ok is presumably another new upload. The overview showing in the UI is owner-confirmed in chat with a screenshot (orchestrator-reported). The trace part of B1 stays open (next row). | owner; orchestrator | Closed |
| ~~B1's trace, `queue.process` → `overview.generate` as one App Insights operation, has not been looked up.~~ **Verified 2026-12-19 (workspace query, read-only):** every one of the 117 worker operations in the 3 days before 2026-12-19 20:00 UTC has `queue.process` and `overview.generate` in the same operation. One from the owner's 2026-12-18 test (21:38:53 UTC) runs end to end in one operation: api `POST /upload` → `blob.upload` → `table.insert` → `table.upsert` → `queue.publish`, then worker `queue.process` (2,455 ms) → `blob.download` → `blob.upload` → `table.update` → `overview.generate` (2,369 ms) → `table.upsert` → `table.update` → `queue.delete`, all successful. | orchestrator | Closed |
| Overviews stored by prompt 1 (live 2026-12-13 to the #76 repin) are not rewritten and may contain a secret. **Verified 2026-12-19 (orchestrator read of the stored overview after the owner's live ShareX upload;** 20:16:30 UTC, Envoy access log user agent `ShareX/22.5.0`, 201**):** the screenshot showed a fake credential (`password: …`; owner-reported). The stored overview reads "…displaying the text 'password: [hidden]'. It contains a credential labeled as a password." (`/api/images/<id>`, id redacted). `[hidden]` is the exact marker `redact()` inserts (`REDACTED` in `app/worker/gyazo_worker/overview.py`), and the prompt never asks the model to write it (`prompt.py`), so the code-side removal step is the likely source (design-verified link; one live case). The prompt-1 overviews themselves were not checked. | orchestrator | M9 known gaps (the M9 status section in this file, written at M9 close): teardown deletes them (D-056); stated in the README until then |
| ~~B3 model-change trigger runs not recorded.~~ **Verified 2026-12-19:** two throwaway PRs, closed unmerged. #134 changed only a comment in `infra/terraform/modules/ai/variables.tf`: `evals` run 50519016554 said "Evals needed: 1 watched change(s)" and ran the suite, 26/30 (86.7 %), $0.00082 per image. #135 changed only a comment in `templates/configmap-worker-ai.yaml`: run 50519023362 (re-run after the evals queue cancelled it) ran the suite, 26/30, $0.00082 per image. | orchestrator | Closed |
| ~~B2 read-back not recorded.~~ **Verified 2026-12-18:** `az resource show` on `oai-gyazo-dev` returns `disableLocalAuth: true` (D-043). | orchestrator | Closed |
| A1 scale-out under live traffic (D-041): not exercised, the HPA stayed at 1 in experiment 5. | orchestrator | M9 known gaps (re-targeted by the pm, 2026-12-13) |
| Keep-alive fix (`--timeout-keep-alive 75`, #70) has no "0 `UC`" proof. Experiment 5 saw no 5xx at the gateway during its run (verified, `promql-edge-by-class.json`), which is consistent with the fix but not the planned `load-sparse` run. | orchestrator | M9 |
| Whether ci-apply can purge the soft-deleted OpenAI account on destroy (D-043). | orchestrator | M9 teardown checklist |
| ~~No M-AI retro yet.~~ **Closed 2026-12-18:** [`docs/retro/m-ai-m6.md`](retro/m-ai-m6.md) (#114), proposals pending owner approval. | orchestrator | Closed |
| ~~`aks-power` stop runs hours late.~~ **Closed 2026-12-18 (D-052):** a Logic App stops the cluster; a manual run stopped it, and the first scheduled run (2026-12-19 06:17 UTC) succeeded and left the cluster Stopped (orchestrator-observed). | orchestrator | Closed |
| ~~`evals` is not a required check.~~ **Closed 2026-12-17:** owner approved, 12th required check. | owner decided | Closed |

### M5 — done, signed off 2026-12-18

Owner signed off in chat on 2026-12-18 ("Sign off on both with the recommended approaches"; orchestrator-reported). Open gaps below keep their owners and triggers.
Acceptance: "`helm lint`/template diff; redeploy no downtime".

Evidence (run by the orchestrator; details in D-049 and `deploy/helm/README.md`):
- **Verified (lint and template diff):** `helm lint --strict` passes, also in CI. The render matches the old manifests except for the intended differences listed in `deploy/helm/README.md`, and `kubectl diff` against the cluster showed the same list.
- **Verified (2026-12-17 02:46:50 UTC):** the chart adopted the running objects in place (`helm install --take-ownership`, revision 1, owner-approved). Both rollouts finished and the replica counts didn't change.
- **Verified, at a limited sampling rate (redeploy without downtime):** that install replaced the api and worker pods. Meanwhile 141 of 141 public requests returned 200, about 2 per second, at most 0.9 s apart. A gap of up to about a second could have been missed.
- **Verified:** the smoke Job passed all 15 checks, no errors in the api or worker logs, the KEDA ScaledObject is Ready.

Known gaps:

| Gap | Owner | Close by |
|---|---|---|
| `helm upgrade` and `helm rollback` have not been run, and Argo CD replaced both on 2026-12-17 (D-050). A deploy by merge and a rollback by `git revert` are now verified instead ([experiment 4](../experiments/04-bad-deploy/results.md)). **Closed 2026-12-18:** owner accepted at M5 sign-off. | owner | Closed |
| ~~The api restart fix is not measured: re-run experiment 1a (api pod delete).~~ **Closed 2026-12-18** (owner approved the run in chat, orchestrator-reported): window 2.0 s with 4 failed views (was 2.5 s, 5–6), Ready 4 s after creation (was 11–12 s), data check PASS ([results](../experiments/01-kill-pod/results.md), re-run section). | orchestrator | Closed |
| ~~Three old ConfigMaps are still in the cluster (two `appinsights-<hash>`, one `worker-ai-<hash>`).~~ **Closed 2026-12-18:** deleted with the owner's approval in chat (orchestrator-reported); nothing referenced them beforehand, and the app stayed Synced Healthy. | orchestrator | Closed |
| ~~Undo to kustomize and an install on a new cluster are untested.~~ **Closed 2026-12-18:** the kustomize files were removed (last commit with them: `34c2e2c`); rollback is `git revert` (experiment 4). Still in `deploy/manifests`, applied by file: the namespace, both SecretProviderClasses, the Envoy PodMonitor and `experiments/`. An install on a new cluster stays untested. | orchestrator | Closed; new-cluster install re-targeted to M9 (teardown and rebuild) |
| ~~How ArgoCD gets the App Insights connection string is undecided.~~ **Closed 2026-12-17:** option A, a ConfigMap made outside git (D-050). | owner decided | Closed |
| ~~CLAUDE.md described `kubectl apply -k` as the pre-approved way to deploy the app.~~ **Closed 2026-12-17:** the owner agreed to narrow classes 3 and 4 (D-050). | owner decided | Closed |
| ~~The milestone explainer `docs/learning/m5.md` is not written.~~ **Closed 2026-12-17** (#90). | tutor | Closed |

### M6 — done, signed off 2026-12-18

Owner signed off in chat on 2026-12-18 ("Sign off on both with the recommended approaches"; orchestrator-reported). `render diff (Helm chart)` became the 13th required check on `main` the same day (owner-approved; `gh api` on required_status_checks lists 13 contexts). Open gaps below keep their owners and triggers.
Acceptance: "Git commit → synced deploy; rollback documented".

- **Verified (2026-12-17 03:04:53 to 03:05:14 UTC):** Argo CD adopted the running app and synced it to `main` 79f7daf. 96 of 96 public requests returned 200 meanwhile, at most 0.7 s apart, and the smoke hook passed all 15 checks (D-050).
- **Verified (2026-12-17 06:20 to 06:34 UTC, [experiment 4](../experiments/04-bad-deploy/results.md)):** Argo CD acted on three merges by itself. A good version was live 117 s after its merge. A version with an image that doesn't exist never got traffic. Its `git revert` was live 323 s after the merge. 927 of 927 page requests returned 200.
- **Documented:** rollback by `git revert` (`deploy/argocd/README.md`).

Known gaps:

| Gap | Owner | Close by |
|---|---|---|
| ~~No deploy has been triggered by a merge yet; rollback is untested.~~ **Closed 2026-12-17** (experiment 4). | orchestrator | Closed |
| ~~Self-heal is untested.~~ **Closed 2026-12-17:** a manual change was undone in 0.68 s, without a restart (experiment 4, section 9). | orchestrator | Closed |
| A pinned image digest that doesn't exist passes every *required* check (experiment 4). **Live since 2026-12-17 (#102, D-051):** a CI job that looks for the digest in the build run's log or in `main`'s history. It doesn't ask the registry. **Required since 2026-12-18** (owner-approved at M6 sign-off): a missing digest now fails a required check (`scripts/render_diff.py` exits 1 on any FAIL). It still doesn't ask the registry. | orchestrator | Closed |
| CI doesn't open image-bump PRs yet. **Postponed by the owner (2026-12-17):** a GitHub App is the chosen way (approved, not created). Until then the orchestrator edits the digests by hand, so deploys are automatic only from the reviewed merge on. | owner creates the app; orchestrator | M9, before the README and demo |
| ~~Nobody is alerted when a sync or its smoke test fails.~~ **Closed 2026-12-18 (D-053):** rule group `prg-gyazo-dev-argocd` applied (apply run 50349645171), and `argocd_app_info` arrives in the workspace. An alert firing has not been seen: that needs a failed sync, which needs its own approval. | orchestrator | Closed; firing test with the next experiment |
| Argo CD's egress is unrestricted, and the `default` AppProject stays permissive. | orchestrator | M9 known gaps |
| ~~Helm's release Secret and old ConfigMaps still hold the connection string (an identifier, not a password).~~ **Closed 2026-12-18:** `sh.helm.release.v1.gyazo.v1` and the three old ConfigMaps deleted with the owner's approval in chat (orchestrator-reported). Argo CD's own copy in its cache is not checked. | orchestrator | Closed |
| Class 4 has no mechanical backstop: it relies on the reviewer comparing renders and digests. **Reduced 2026-12-17 (#102, D-051):** a CI job writes the render diff to the job summary and says whether only digests changed. It informs; the reviewer still decides. **Seen on a real deploy PR 2026-12-18 (#112):** "render: digests; new images: 2", both digests "pushed by build run 50370234893" (job run 50370690704). **Required check since 2026-12-18** (owner-approved). Non-digest changes are reported, not blocked; the reviewer still decides (accepted at M6 sign-off). | orchestrator | Closed (residual accepted) |
| The "stop if the diff shows anything else" step is a written rule only, and it was not followed once (D-050). **Since 2026-12-17 (#102, D-051):** the render-diff job (`scripts/render_diff.py`) prints a class-4 verdict that says whether anything other than image digests changed. **Accepted 2026-12-18 at M6 sign-off:** the job scripts the comparison and is now a required check; its class-4 verdict is shown on every chart PR. | owner | Closed (accepted) |
| The Argo CD UI has no login: anyone who can port-forward can read it, including the old copy of the connection string. There is no public address. | orchestrator | M9 known gaps |
| ~~The milestone explainer `docs/learning/m6.md` is not written.~~ **Closed 2026-12-17.** | tutor | Closed |

### M6b — done with gaps, signed off 2026-12-19
Signed off 2026-12-19 under the same standing grant as M-AI (D-057; orchestrator-reported). The orchestrator's recommendation it applies: sign off now and carry the lifecycle-rule check as an M9 known gap. Open gaps below keep their owners and triggers.

Acceptance: "Without the key: 401, nothing listed or deleted. With it: all uploads listed, including ShareX; a deleted image's `/i/`, `/v/` and thumbnail are gone".

Evidence (details in the D-048 build addendum):
- **Verified (2026-12-17, live, public address):** listing and deleting without a key or with a wrong one answer 401. The backfill added the 509 older images; its check afterwards found none missing from the index.
- **Verified (2026-12-17, local stack with Azurite, real browser):** history, paging, the phone layout and a delete through the page. Afterwards `/i/`, `/v/` and `/api/images/<id>` answered 404 and no row was left behind.
- **Verified (tests, local):** without the key or with a wrong one, listing and deleting answer 401 without touching storage. With it, uploads are listed newest first and in pages. After a delete, `/i/`, `/v/` and `/api/images/<id>` answer 404, and the blobs and table rows are gone.
- **Verified (tests, local):** a delete that fails at any of its five steps hides the image at once and finishes on a retry. A delete before any of a worker job's nine storage calls leaves nothing behind (real worker and API code, in-memory storage).
- **Verified (tests, local):** web UI states and the delete confirmation, in jsdom, not in a browser.
- **Design-verified:** no new IAM or configuration.
- **Verified 2026-12-18 (owner's live test, api logs):** listing and deleting with the key on the live site (gaps table below). **Verified 2026-12-19:** a new ShareX upload (20:16:30 UTC, user agent `ShareX/22.5.0`, 201) followed by two History loads (`GET /api/images` → 200). The new image's presence in the list is design-verified, not observed (ShareX and the web page share `POST /upload`, which writes the History index); the owner can confirm.

Known gaps:

| Gap | Owner | Close by |
|---|---|---|
| ~~Listing and deleting with the key haven't run against real Azure Storage.~~ **Verified 2026-12-18, owner's live test (orchestrator-reported) backed by api logs:** History listed the uploads (api log: `GET /api/images` requests) and the owner deleted one; the api logged `DELETE /api/images/<id>` → 204 (read with `kubectl logs`, id redacted). | owner; orchestrator | Closed |
| ~~The new routes have no edge rate limit.~~ **Closed 2026-12-17:** live and verified, including the 429 (D-028 addendum). | orchestrator | Closed |
| ~~Uploads from before M6b are missing from the history.~~ **Closed 2026-12-17:** backfill run, owner-approved. | orchestrator | Closed |
| ~~A new ShareX upload appearing in History was not checked.~~ **Verified 2026-12-19:** owner's ShareX upload (Envoy log: `ShareX/22.5.0`, 201 at 20:16:30 UTC), then History loaded twice (api log: `GET /api/images` → 200). The image appearing in the list is design-verified (same `POST /upload` path as the web page) unless the owner confirms it. | owner | Closed (residual: design-verified) |
| Finishing open deletes before an api rollback is a written rule only. The rollout itself is done, in the planned order. | orchestrator | Before any api rollback |
| The lifecycle rule for old versions of deleted images is applied (2026-12-17), but no policy run has been seen. **2026-12-18:** a test image was deleted (row above); the rule (`delete-previous-image-versions`, versions older than 1 day under `images/`, enabled) and versioning are confirmed with `az storage account management-policy show` and `blob-service-properties show`. Listing the deleted blob's versions needs a data-plane read role the orchestrator's login doesn't have (`az storage blob list --include v` → 403); granting one is IAM (ask list). | orchestrator; owner decides (role or portal check) | M9 known gaps (the M9 status section in this file, written at M9 close). Re-targeted at sign-off 2026-12-19: the rule can't have run yet; check the version is gone after 2026-12-20 (portal), before teardown |
| A cached description can outlive its image after a worker crash or an ambiguous backfill match (D-048 build addendum). **Accepted by the owner 2026-12-18, in chat (orchestrator-reported)** as a documented gap. | owner (accepted) | Closed; stated in the M9 README |
| ~~The milestone explainer is not written.~~ **Closed 2026-12-17:** `docs/learning/m6.md` covers M6 and M6b. | tutor | Closed |

### M8 — done, signed off 2026-12-19

Owner signed off in chat on 2026-12-19 ("I sign off, please continue, you and the agents"; orchestrator-reported). The auditor passed the close with notes; the pm put it on its 1-day estimate. **Standing approval (owner, 2026-12-19, in chat: "Yes, pre-approve it"; orchestrator-reported):** starting or deallocating the runner VM, and opening the per-session SSH rule for the owner's IP and deleting it when the session ends, need no further ask. Deleting the VM, disk or IP is always asked. Open gaps below keep their owners and triggers.

Acceptance: "Playbook idempotent (2nd run = 0 changes); runner picks up a job; CI check proves no job triggered by `pull_request`, `pull_request_target` or a non-main push targets the self-hosted label, and the self-hosted job has a `main`-only guard (D-044)".

Evidence (design in D-055):
- **Verified (apply runs):** run 50418913926 created the subnet, NSG, public IP and NIC, then failed on the VM (Basv2 quota 0; the quota request was refused). Run 50423118860 (after #126, size `Standard_D2als_v7`, owner-approved) added the VM, the Entra SSH extension and the 03:00 UTC auto-shutdown, and changed the NIC in place (accelerated networking): 3 added, 1 changed, 0 destroyed. The human "Virtual Machine Administrator Login" grant was a local bootstrap apply (1 added).
- **Orchestrator-run, 2026-12-19 (Ansible 2.22 in WSL, over Entra SSH; output kept locally, not in CI):** `site.yml` first run ok=19 changed=14 failed=0. Second run changed=1: the runner directory's mode, fixed in #127. After the fix, `reset.yml` (changed=4) and then `site.yml` again: ok=16 **changed=0** failed=0. `ansible-playbook --syntax-check` passes for all three playbooks; `ansible-lint` (production profile) reports 0 failures.
- **Verified (run 50427695586, `runner.yml` on `main`):** the owner approved the `runner` environment gate (`gh api .../runs/50427695586/approvals`: state approved, by the owner). A just-in-time runner started by `run-job.yml` (config passed on stdin, never in argv) picked the job up: "Machine name: 'vm-gyazo-runner-dev'", `uid=1001(runner) groups=1002(runner)`, and the check step printed "no extra groups, no sudo, no IMDS". The runner removed itself after the job (no longer listed by the runners API).
- **Verified (PR #128, run 50441956061, closed unmerged):** a throwaway `pull_request` workflow targeting `[self-hosted, gyazo-runner]` made the required check **self-hosted runner guard** fail, with three errors: trigger not allowed, no `main`-only guard, no `runner` environment. `python lint / test` failed too (`test_repo_workflows_pass` runs the same check).
- **Verified (run 50441953674):** `runner.yml` dispatched from a non-`main` branch: the job was skipped.
- **Verified (`gh api`, 2026-12-19 UTC):** "self-hosted runner guard" is the 14th required check on `main`; the `runner` environment requires the owner's review and allows only `main`.
- **Orchestrator-observed (`az`, 2026-12-19):** after the session the SSH rule was deleted (the NSG has 0 rules) and the VM was deallocated.

Known gaps:

| Gap | Owner | Close by |
|---|---|---|
| ~~The 03:00 UTC auto-shutdown can stop the VM while a job waits at the gate.~~ **Closed 2026-12-19:** `ansible/README.md` "Limits" says to approve before 03:00 UTC, or start a new runner. | orchestrator | Closed |
| Not checked: whether Terraform leaves the hand-made SSH rule alone (the NSG resource has no `security_rule` blocks, so it should). Needs a plan while the rule exists. | orchestrator | Next SSH session, or M9 teardown |
| The first JIT runner (killed by the shutdown) is still listed as offline. GitHub removes offline ephemeral runners by itself; removing it by hand is a `gh api -X DELETE` (ask list). | orchestrator | Check at M9 |
| The VM's outbound traffic to the internet is not restricted (D-055); IMDS and WireServer are blocked for the runner user. | orchestrator | M9 known gaps |
| Low findings from the #124 review not done: `force_handlers` for the iptables save, the stdin `read` fallback, CODEOWNERS for `scripts/` and `ansible/`, a README note on `known_hosts` after a rebuild, the short-job wait race. | orchestrator | M9 |
| The Ansible runs are evidence from the orchestrator's machine, not CI. | orchestrator (accepted) | Stated in the M9 README |
| Teardown: the VM, disk, public IP and NIC cost about $6 a month while deallocated. Deleting them is a destroy and needs the owner's yes. | owner | After the LinkedIn posts (M9) |
| ~~The milestone explainer `docs/learning/m8.md` is not written.~~ **Closed 2026-12-19** (`docs/learning/m8.md`). | tutor | Closed |

### M9 — in progress (README, write-ups, teardown)
Acceptance: "Fresh-read review; `az resource list` empty after destroy".

Evidence so far:
- **Verified (fresh-read review, criterion 5):** README rewritten for a cold reader (#132); a fresh reviewer's cold read passed with fixes, all applied before merge.
- **Design-verified (teardown procedure):** [`docs/runbooks/teardown.md`](runbooks/teardown.md) and D-056 (Proposed). Nothing has been destroyed yet; teardown waits for the owner's LinkedIn posts and a yes for each step.
- **Verified (explainer):** [`docs/learning/m9.md`](learning/m9.md) (#137), teardown described as the plan.
- **Not yet run:** teardown and the empty `az resource list` (criterion 7).

Known gaps carried to M9. Every row the earlier tables send to "M9" or "M9 known gaps" lands here, with what happens to it. "Accepted" means kept as a documented risk for a short-lived demo; the README states the ones a reader should know.

**Before teardown** (checks that need the stack up):

| Gap (origin) | Owner | Close by |
|---|---|---|
| Lifecycle rule removing a deleted image's old version: no policy run seen (M6b) | orchestrator; owner (portal) | After 2026-12-20, before teardown step 1: portal check of the deleted blob's versions, else accepted |
| ~~AI spend re-check against the $2 budget (M-AI).~~ **Verified 2026-12-19 (Cost Management query, orchestrator):** actual cost for service `Foundry Models` in `rg-gyazo-dev`, 2026-12-13 to 2026-12-19: **$0.53** (the last hours may lag). | orchestrator | Closed |
| Destroy guard's blocking path never run live (M1) and whether CI can purge the soft-deleted AI account (M-AI) | orchestrator; owner (each step) | Teardown step 1b (guard) and step 3 (purge), D-056 |
| Whether Terraform leaves the hand-made SSH rule alone (M8) | orchestrator | Next SSH session's plan, else gone at teardown |
| Overviews stored by prompt 1 may contain a secret (M-AI); live removal is now seen (#139) | orchestrator | Teardown deletes them; stated in the README until then |
| Alert email delivery untested: action group `ag-gyazo-dev` has 0 receivers (M4) | owner adds an email receiver in the portal; orchestrator checks a fired notification | Before teardown, else accepted as untested (stated in the README) |
| An install on a new cluster (Helm + Argo CD from empty) is untested (M6); success criterion 1 is design-verified | owner decides whether to rebuild | Before or instead of teardown: a rebuild, else stays design-verified (stated in the README) |

**Gone at teardown** (the resource disappears with the stack):

| Gap (origin) | Owner | Close by |
|---|---|---|
| Nightly stop could fail silently if GitHub disables scheduled workflows (M1; the Logic App now stops the cluster, D-052) | owner | Teardown |
| cert-manager renewal across a stop (M3) | orchestrator | Teardown |
| Dsv6 quota 10 → 16 vCPU (M3): a subscription quota, which outlives the stack | orchestrator | Moot at teardown (nothing left to scale) |
| KEDA operator ServiceAccount annotation applied by hand (M4) | orchestrator | Teardown |
| Argo CD egress unrestricted, `default` AppProject permissive, UI without login (M6) | orchestrator | Teardown; partly stated in the README (the UI) |
| Runner VM outbound traffic not restricted (M8); stale offline JIT runner listed (GitHub removes it by itself; manual delete is on the ask list) | orchestrator | Teardown; the outbound traffic is stated in the README |
| Runner VM, disk, public IP and NIC cost about $6 a month while deallocated (M8) | owner (destroy) | Teardown step 1b or 2 (D-056), after the LinkedIn posts |
| Images nobody deletes are kept until teardown (M1 retention); two App Insights log rows with an image ID, accepted by the owner (M4) | owner | Teardown (and the 30-day workspace retention for the log rows) |

**Accepted for the demo** (not fixed; each is documented where it started). Accepted by the orchestrator under the standing grant (D-057), not one by one by the owner, except where marked; the owner may overrule any row:

| Gap (origin) | Owner | Close by |
|---|---|---|
| Defense in depth: egress 443 to any host, API server reachable from pods, no default-deny in the edge namespaces, XFF trust range, chart images tag-pinned, api ingress NetworkPolicy negative test, Key Vault Secrets Officer drift, one registry per RG, second lock file (M3) | orchestrator | Accepted; partly stated in the README (egress, default-deny) |
| No periodic Trivy report of unfixed CVEs (M3) | orchestrator | Accepted |
| Upload is three non-atomic writes (M3, M4, M-AI; D-045) | orchestrator | Accepted; the README states it and the sweep that would catch it |
| Each api restart ≈ 2 s outage with one replica (M3) | owner decides (cost/retry); has not picked a fix | Carried as accepted unless the owner picks one |
| SLI blind at zero traffic; no synthetic probe (M4) | orchestrator | Accepted |
| No dead-letter queue (M4; "revisit if M-AI adds failure modes": the M-AI retry, D-043 addendum, keeps failed descriptions retriable without one) | orchestrator | Accepted |
| `checkov` can't parse `modules/monitoring/alerts.tf` (M4) | orchestrator | Accepted |
| Drain-free node scale-down untested (M4, D-034); experiment 1 follow-ups 4, 5, 7, 8 (M4) | orchestrator | Accepted |
| Slow or hanging model untested; overview double-pay on redelivery; A1 scale-out under live traffic; keep-alive "0 `UC`" proof (M-AI) | orchestrator | Accepted; the slow-model risk is stated in the README |
| Changes the evals don't see (M-AI, D-046) | orchestrator | Accepted; stated in the README |
| Image IDs in container stdout logs (M-AI, D-047) | orchestrator | Accepted; stated in the README (logs are not shipped anywhere) |
| The Ansible runs are evidence from the orchestrator's machine, not CI (M8) | orchestrator (accepted) | Stated in the README |
| Dashboard panels for AI cost/latency, worker replicas, dequeue count, edge availability not built; the metrics are in Prometheus (M4, M-AI) | orchestrator | Accepted |
| `promtool rules test` is not a required check on `main` (M4) | owner decides (branch protection); not yet answered | Carried until the owner answers; moot at teardown |
| Low findings from the #124 review (M8): `force_handlers`, the stdin `read` fallback, CODEOWNERS for `scripts/` and `ansible/`, the short-job wait race (the `known_hosts` note is done) | orchestrator | Orchestrator-accepted, owner not asked; the VM is deleted at teardown |
| CI doesn't open image-bump PRs; the GitHub App was postponed by the owner (M6) | owner | Moved to "Later" (owner's postponement, 2026-12-17) |

Still to do for M9 close: the checks in the first table, teardown (each step asked), the `az resource list` evidence, the M9 retro, the auditor, and the owner's sign-off.
