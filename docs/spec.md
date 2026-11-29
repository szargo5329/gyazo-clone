# Spec — Gyazo-style image platform on Azure

## Goal
Demonstrate platform engineering on Azure, integrated with AI: reproducible infra (Terraform), GitOps delivery, OIDC CI, built-in observability with an SLO, documented failure experiments, and an AI screenshot overview run like a production dependency (evals in CI, privacy, cost and failure handling). The product is a vehicle; the platform and the way the AI step is operated are the point.

## Product scope (single-user demo)
- **Upload:** `POST /upload` (multipart) with the owner API key (`X-API-Key`). Clients: web UI (paste / drag-drop / file picker) and ShareX custom uploader. Same endpoint.
- **Types:** PNG, JPEG, GIF, WebP. Size cap (default 10 MB). Validated by magic bytes, not just extension.
- **Link:** returns `https://<host>/i/<id>`; `id` = 22 chars base62 (~128 bits random), unguessable.
- **View:** `GET /i/<id>` is public; the API redirects (302) to a user-delegation SAS URL for that blob, valid ≤ 5 minutes. Image bytes never stream through the API.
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

## Later (only after M6, each optional)
- Semantic search / RAG / agents over overviews (one model call per image is not RAG).
- Private endpoints for storage/Key Vault (cost vs. security trade-off, see decisions). The M-AI privacy decision may pull this forward.
- CDN (Azure Front Door, the CloudFront equivalent): skipped for now. Images are served through per-view SAS links that expire within 5 minutes, which a shared cache works against. The monthly base fee would also take most of the $50 budget for a one-user demo. Worth it at real scale with public or long-lived content.

## Success criteria (= definition of done)
1. Clean subscription → running system using `infra/bootstrap`, `infra/terraform` and documented steps.
2. Delivered via ArgoCD; CI uses GitHub OIDC (no long-lived Azure secrets in GitHub).
3. Grafana dashboards, alerts, and ≥1 SLO (availability of `GET /i/*`, 99.5% over 7d, multi-window burn-rate alert) working against real traffic.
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
| M4 | Queue + KEDA worker, OTel traces (Tempo), SLO + alerts; experiments 2–3 | 2 d | Trace spans API→queue→worker; burn-rate alert fires in experiment |
| M-AI | AI screenshot overview: vision model (preferably keyless via workload identity; an API key would live in Key Vault and needs its own decision), eval suite in CI, privacy/retention decisions, cache + cost metric, graceful failure (see "AI overview"). After M4 because it needs the queue worker and traces. | 2–3 d | Eval suite green in CI with pass rate, cost/image and latency recorded; a prompt change that drops below threshold fails the build; model-down experiment (5): upload/view still work |
| M5 | Helm chart replaces manifests | 1 d | `helm lint`/template diff; redeploy no downtime |
| M6 | ArgoCD GitOps; CI bumps image tag; experiment 4 (bad deploy + rollback) | 1–2 d | Git commit → synced deploy; rollback documented |
| M7 | Logs (Loki) correlated with traces | 0.5–1 d | Log → trace link in Grafana |
| M8 | *(optional)* Ansible-configured self-hosted runner VM in VNet | 1 d | Playbook idempotent (2nd run = 0 changes); runner picks up a job |
| M9 | README, write-ups, cost notes, teardown | 1 d | Fresh-read review; `az resource list` empty after destroy |

Cost control: AKS 1 small system node pool (+ autoscaler min 1), stop cluster (`az aks stop`) when not working, budget alert, teardown at the end.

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
- **Acceptance (verified, owner, 2026-11-23):** ShareX 22.4 with `app/sharex/gyazo-clone-local.sxcu` → `POST /upload` 201 → link copied → `GET /i/m5XeV3O06juIgQXPC7TfSw` 302 → image shown in the browser. API log shows both requests; `/api/images/<id>` reports `ready`, 158×55, with a thumbnail. ShareX needed "After capture tasks → Upload image to host" turned on (now in `docs/local-dev.md`).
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
| ~~Docker base images pinned by tag, not digest; no image scan yet.~~ Fixed in code (D-026): tag@digest pins, Trivy gate in `build.yml`. **Verified locally** (both images scan clean); closes when the first CI run is green. | orchestrator | M3 |
| Trivy gates on fixable HIGH/CRITICAL only; no periodic full report of unfixed CVEs (D-026). | orchestrator | M4 (with alerts) |
| Nightly AKS stop (D-025) fails silently if GitHub disables scheduled workflows after 60 days of repo inactivity. Backstop: the budget alerts (D-017). | owner | M9 (or when the repo goes quiet) |
| Only one registry may exist in `rg-gyazo-<env>` (AcrPush is RG-scoped, D-024); not enforced in code. | orchestrator | M3 close (tighten scope or add a check) |
| Upload isn't atomic: if the table insert or enqueue fails after the blob write, an orphan blob (or a `pending` record with no job) is left. | orchestrator | M4 (janitor/expiry with the queue work) |
| ~~The early body-size check trusts `Content-Length`; a lying client is still cut off at cap+1 bytes in the route, but Starlette may spool up to the real body.~~ Fixed in code (D-028): Envoy buffers `/upload` bodies and refuses anything over 10304Ki with 413 before the API sees it. **Verified locally** (k3s: limit exact to the byte, chunked and PUT included). Closed 2026-11-28. **Verified (live AKS):** a chunked `POST /upload` of 10,551,297 bytes (one byte over the cap, no `Content-Length`) from the owner's machine → 413. The exact-to-the-byte boundary and PUT were checked locally only. | orchestrator | Closed in M3 (live verification on AKS) |
| No alerting on stuck jobs: a poison job retried about 2,300 times unnoticed (see lesson). Need an alert on queue message age / dequeue count. | orchestrator | M4 (SLO + alerts) |
| No image retention policy: images are kept until teardown (storage soft-delete only). Screenshots often hold secrets, so decide how long images (and later overviews) live and enforce it (lifecycle rule or janitor). | orchestrator proposes, owner decides | M4 (janitor), and before M-AI stores any overview |
| Egress allows TCP 443 to any host (D-027); no FQDN-level restriction. Exfiltration path if a pod is compromised. | orchestrator proposes, owner decides (cost) | M4 threat review (Cilium FQDN policy or firewall) |
| ~~Cilium CIDR semantics untested: confirm the 443 rule does not allow in-cluster traffic (curl from the api pod to another pod/node IP on 443 must fail). Not run at the first deploy.~~ Closed 2026-11-27. **Verified:** Python socket connects from the api pod (`kubectl exec`): worker pod :443 and :8000, CoreDNS pod :443, node IP :443 and example.com:80 all TIMEOUT (dropped); blob storage :443 CONNECTED (control). | orchestrator | Closed in M3 |
| Residual: the AKS API server endpoint is reachable from pods on 443 (Cilium treats it as outside the cluster, so the 443-anywhere rule admits it). Pods hold no Kubernetes token (automount off; the workload identity token's audience is Entra only), so they can reach it but not authenticate. | orchestrator | M4 threat review |
| Image digests in `kustomization.yaml` are hand-pinned; pinning is not automated. (Digests exist in ACR. **Verified:** both pods pulled them at the first apply on 2026-11-27.) | orchestrator | M6 (ArgoCD) |
| No `ephemeral-storage` requests/limits on containers (emptyDirs have `sizeLimit` only). | orchestrator | M5 (Helm chart) |
| Label `app.kubernetes.io/managed-by: kustomize` becomes wrong when Helm takes over. | orchestrator | M5 |
| ~~Ingress to api admits every pod in `envoy-gateway-system`, not only the proxy pods.~~ Fixed in code (D-028): the rule also needs the proxy pod labels of Gateway `edge/public`. **Verified locally** (k3s: proxy reaches the api, another pod in the namespace is refused). **Positive path verified on AKS (2026-11-28):** the Envoy proxy reaches the api through the policy (public `/healthz` → 200, uploads reach the api). **Untested on AKS:** the negative case (a non-proxy pod in `envoy-gateway-system` refused by Cilium); the positive path alone doesn't show the label selector is enforced. Closes with that negative test. | orchestrator | M3 close (negative test on AKS) |
| No NetworkPolicy (default deny) in `envoy-gateway-system`, `cert-manager` or `edge` (D-028). | orchestrator | M4 threat review |
| uvicorn trusts `X-Forwarded-For`/`-Proto` from the whole pod CIDR `10.244.0.0/16`, not only the Envoy proxy pods (D-028). A compromised pod that can reach the api could forge its client IP, but NetworkPolicy already limits api ingress to the proxy pods. | orchestrator | M4 threat review |
| Envoy Gateway and cert-manager images are pinned by tag through the chart version, not by digest; `envoy-gateway-system` enforces PSA baseline until the AKS install shows no restricted warnings (D-028). Chart digests matched the README pins at the AKS install (2026-11-28); the images inside are still tag-pinned. **PSA, verified (2026-11-28):** `kubectl label --dry-run=server --overwrite ns envoy-gateway-system pod-security.kubernetes.io/enforce=restricted` → labeled, no warnings, so the namespace can move to enforce restricted (proposed; `namespaces.yaml` not changed yet). | orchestrator | M3 close |
| ~~`--forwarded-allow-ips` only takes effect after CI builds the new api image and its digest is repinned in `deploy/manifests/kustomization.yaml`.~~ Closed 2026-11-28. **Verified (live AKS):** after the public uploads above, the api log shows the caller's real public IP on all 10 upload lines and no 10.244.x.x address (`--forwarded-allow-ips` plus `externalTrafficPolicy: Local` through the Azure LB). | orchestrator | Closed before the gateway went public (M3) |
| ~~D-029 public-IP reader grant is design-verified only (cloud-provider-azure source). Confirm when the first gateway LoadBalancer Service gets the static IP (no `AuthorizationFailed` in `kubectl describe svc`).~~ Closed 2026-11-28. **Verified (live AKS):** Gateway `edge/public` Programmed=True with address 172.169.202.160 (= `pip-gyazo-dev`); the LoadBalancer Service events show EnsuringLoadBalancer → EnsuredLoadBalancer and no `AuthorizationFailed`. Still true: ci-apply's ABAC allows this role to go to any non-CI principal in the RG; review enforces the intended assignee (D-029). | orchestrator | Closed at the first edge install (M3) |
| Owner's Key Vault Secrets Officer role (vault scope) was assigned by hand on 2026-11-27 to set `owner-api-key`; it is not in Terraform (drift). Codify it in the keyvault module or record why it stays manual. | orchestrator proposes, owner decides (IAM) | M3 close |
| `scripts/smoke.py` runs by hand through a port-forward; there is no post-deploy smoke in CI. **In progress (D-030):** an in-cluster smoke Job (`deploy/manifests/smoke`) runs it against the public URL with the owner key from Key Vault, so in the normal workflow no human or agent handles the key; run by hand with `kubectl create job --from=cronjob/smoke`. **Applied 2026-11-28** (server dry run, then apply). **First run** (`smoke-20261128194033`): the CSI mount of `owner-api-key` as `id-gyazo-smoke-dev` worked without the webhook label (**verified**), and the pod reached Envoy through the smoke NetworkPolicy (reached Envoy and received its staging certificate, **verified**), then failed with `CERTIFICATE_VERIFY_FAILED` because the staging CA isn't trusted (expected). **Full run verified (2026-11-28):** `smoke-20261128195641` passed 15/15 in the cluster against the public HTTPS URL, key from Key Vault via CSI as `id-gyazo-smoke-dev`; `smoke-20261128200935` passed 15/15 again after the D-033 trim. The manual-Job part of this gap is closed; the CI/post-deploy part stays open for M6. Still **untested:** whether the in-cluster request short-circuits to Envoy or hairpins through the Azure LB (not observed). Prerequisites done: smoke identity created by CI apply run 46189147028, client ID pinned in the service account and SecretProviderClass, first `gyazo-smoke` image pushed by build run 46189147068 and its digest pinned. It doesn't exercise the Azure LB itself (D-030). The M6 ArgoCD PostSync hook reuses the Job template. | orchestrator | M6 (ArgoCD post-sync); ~~the manual Job by M3 close~~ (done 2026-11-28) |
| `app/smoke/uv.lock` is a second lock file (D-030): its httpx/pillow versions can drift from the root `uv.lock` that CI's e2e runs `smoke.py` with. Repo-wide, no Dependabot `uv`/`pip` ecosystem updates either lock (only Trivy's fixable-CVE gate on the images). | owner, orchestrator | M4 |
| Key Vault Secrets User is vault-wide for the api and smoke identities (D-027, D-030): both can read every secret in `kv-gyazo-<env>`. Same reach today (only `owner-api-key`); a second secret would widen both. Move to per-secret role assignments or a separate vault. | orchestrator proposes, owner decides (IAM) | Before any second secret is added to the vault |

Lesson: the local compose stack had been running images built before the reviewer fixes landed, so a stale test job (fake id, no record) retried about 2,300 times over roughly a day and a half on the old worker. **Verified (compose log, 2026-11-23):** after `docker compose up -d --build`, the worker on `main` logged "no longer exists; dropping job" on the first pass and did not see the job again past the 60 s visibility window (the deleted-record path from D-020). Local stacks need a rebuild after pulling; `docs/local-dev.md` now says so.

### M3 — in progress
Evidence so far:
- **Verified (agent-run, owner-approved local applies, 2026-11-25):** bootstrap IAM from #14 and #16.
  - **First apply** (saved plan, 2 add / 1 change): the condition change and ci-plan's grant succeeded; the owner's grant failed (see lesson).
  - **Second apply** (saved plan from 35bc0e4, 1 add): succeeded. This was approved separately.
  - **`az role assignment list -g rg-gyazo-dev`** (same day) shows:
    - RBAC Administrator for ci-apply. The condition lists Network Contributor (`4d97b98b…`) in the `@Request` set under `roleAssignments/write` and in the `@Resource` set under `roleAssignments/delete`.
    - AKS Cluster User Role for ci-plan.
    - AKS RBAC Cluster Admin for the owner.
  - **Not yet shown:** that there is no drift. Bootstrap has no CI, so a clean re-plan is the drift check, and it hasn't been run.
- **Verified (orchestrator-run on live AKS, 2026-11-28, owner approvals "Approved; steps 0-4" and "Yes, run it"): edge install and public exposure (D-028, D-029).**
  - `deploy/edge/README.md` install steps 0–4 ran as written. Chart digests matched the pins: gateway-crds-helm v1.10.0 `sha256:475c39aa…`, gateway-helm v1.10.0 `sha256:dcb82a14…`, cert-manager v1.21.3 `sha256:e482675a…`. Envoy Gateway and cert-manager pods Running.
  - GatewayClass `eg` Accepted; Gateway `edge/public` Programmed=True with address 172.169.202.160 (= `pip-gyazo-dev`). LoadBalancer Service events: EnsuringLoadBalancer → EnsuredLoadBalancer, no `AuthorizationFailed` (D-029 binding verified).
  - Staging certificate `gyazo-tls` READY=True, issuer "C=US, O=Let's Encrypt, CN=(STAGING) Ersatz Emmer YR2", notAfter Jan 31 2027.
  - External checks from the owner's machine: `curl -I http://…/i/x` → 308, `Location: https://…/i/x`; `https://…/healthz` → 200 `{"status":"ok"}`; 12 `POST /upload` → 10×401 then 2×429; chunked 10,551,297-byte body → 413; the api log shows the caller's real public IP on all 10 upload lines and no 10.244.x.x address.
  - PSA: a server dry run of `enforce=restricted` on `envoy-gateway-system` produced no warnings.
  - Capacity: the proxy pod was Pending on CPU until the autoscaler added a second system node (superseded, see the CPU trim and node 03 entries below; the capacity gap closed 2026-11-29).
- **Verified (2026-11-28): smoke Job first run on AKS (D-030)** — `smoke-20261128194033`: CSI mount as the smoke identity and the network path to Envoy work; TLS verification failed against the staging CA, as expected. Full run waits for the production certificate (superseded, see the full run entry below: `smoke-20261128195641` 15/15).
- **Verified (2026-11-28): monitoring drift closed** — re-plan after apply run 46200838773 reports "No changes".
- **Verified (orchestrator-run after owner approvals, 2026-11-28): Let's Encrypt production certificate (D-028).** `kubectl apply -k deploy/edge` created one CertificateRequest, `gyazo-tls-2` (issuer `letsencrypt-prod`), order valid. Certificate issuer "C=US, O=Let's Encrypt, CN=YR1", notBefore Nov 28 23:57:36 2026, notAfter Feb 26 23:57:35 2027. `curl https://gyazo-dev-px0x8.centralus.cloudapp.azure.com/healthz` with full certificate verification → 200.
- **Verified (2026-11-28): smoke Job full run on AKS (D-030).** `smoke-20261128195641`: 15/15 PASS in the cluster against the public HTTPS URL, key from Key Vault via CSI as `id-gyazo-smoke-dev`. Not observed: short-circuit vs hairpin path.
- **Verified (2026-11-28): RED metrics with real traffic (D-031).** PromQL against `amw-gyazo-dev` after the smoke traffic: `http_requests_total` by route and status class shows `/upload` 2xx and 4xx, `/i/{image_id}` 3xx and 4xx, `/api/images/{image_id}` 2xx, static 2xx and 4xx; `worker_jobs_total{result="ok"}` = 1; p95 from `histogram_quantile` over 10m ≈ 0.00975 s. A visual check of the dashboard in the portal is still pending.
- **Verified (2026-11-28): CPU trim applied (D-033, PR #32).** api, worker and the Envoy proxy restarted at 50m; EG controller at 25m (helm revision 2, chart digest `dcb82a14…`); smoke CronJob at 25m. No Pending pods; strict-TLS `/healthz` 200; `smoke-20261128200935` 15/15. Scheduler-view headroom is about 110m (from `kubectl describe node`), not the 208m the container-request sums suggested.
- **Verified (2026-11-28): node 03 drained (D-033).** The autoscaler reported `scaleDown: NoCandidates` with `aks-system-10791802-vmss000003` at 32% (emptyDir pods block it under the AKS defaults). The owner approved `kubectl drain --ignore-daemonsets --delete-emptydir-data`; all pods rescheduled onto node 02, none Pending, public `/healthz` 200 during and after. Node removal: **verified** 2026-11-29 01:22 UTC: the autoscaler marked aks-system-10791802-vmss000003 toBeDeleted and the pool went to count 1; `kubectl get nodes` shows only vmss000002, no Pending pods, `kubectl describe node` CPU requests 1792m (94%), and smoke-20261128202223 passed 15/15 (smoke Job names carry the local time, EST, UTC−5; the removal time is UTC).

Lesson (agent-observed from the apply output, 2026-11-25): the first bootstrap apply only partly succeeded.
- Two changes applied. The third was rejected with `400 RoleAssignmentCannotContainHtmlTags` because its description contained `rg-<env>`.
- That text is checked by Azure's API at create time, not by Terraform: `terraform plan`, validate, tflint and checkov all passed it.
- The fix (#16) was a separate reviewed PR, and the re-plan (1 to add) was approved again by the owner rather than reusing the first approval.
- Rule: no angle brackets in strings Azure receives (descriptions, tags). Comments and Terraform variable descriptions are fine.

Lesson (verified from run logs, 2026-11-28): the first managed-Prometheus CI apply (run 46194847561) failed partway.
- AKS configuration changes require the cluster to be Running; the nightly stop makes a CI apply that touches the cluster fail partway (400 OperationNotAllowed). Start the cluster (aks-power, owner-approved) before merging/applying anything that changes `azurerm_kubernetes_cluster`.
- Recovery: aks-power start (run 46197489968), then an owner-approved manual `apply.yml` dispatch (run 46197956096): 3 added, 2 changed, 0 destroyed.
- Plan, validate and lint can't see power state. Now in `docs/workflow.md` (Approving a CI apply) and the D-032 amendment.

Known gaps (M3, new in this milestone; earlier M3-triggered gaps are in the M2 table above):

| Gap | Owner | Close by |
|---|---|---|
| ~~`worker_queue_depth` reads NaN on AKS: the worker's Storage Queue Data Message Processor role lacks `queueServices/queues/read` (**verified** 2026-11-28 via `az role definition list`), so Get Queue Metadata fails (D-031). Needs Storage Queue Data Reader on the `image-jobs` queue for the worker identity; separate infra PR, this PR (branch `infra/managed-prometheus`) adds it; closes when applied.~~ Closed 2026-11-28. **Verified:** apply run 46194847561 created `worker_roles.queue_reader`; after the owner-approved `kubectl apply -k deploy/manifests`, PromQL against `amw-gyazo-dev` returns `worker_queue_depth` = 0 (a number, not NaN). | orchestrator proposes, owner approves (IAM) | Closed before the dashboard relies on `worker_queue_depth` |
| ~~Let's Encrypt production certificate not issued yet. Staging issued (2026-11-28); this change switches the Gateway annotation to `letsencrypt-prod`. Production counts against the `azure.com` limit shared with every Azure customer (D-028), so it is requested once and Secret `gyazo-tls` is kept. Closes when `kubectl -n edge get certificate gyazo-tls` shows READY=True with a production issuer (no "STAGING") and `curl` works without `-k`.~~ Closed 2026-11-28. **Verified:** after the owner-approved `kubectl apply -k deploy/edge`, one CertificateRequest `gyazo-tls-2` (`letsencrypt-prod`), order valid; issuer "C=US, O=Let's Encrypt, CN=YR1", notAfter Feb 26 23:57:35 2027; `curl` to `/healthz` with full verification → 200. | orchestrator; owner approves the `kubectl apply -k deploy/edge` | Closed (production issuer, `curl` without `-k`) |
| cert-manager webhook (`failurePolicy: Fail`) and Envoy Gateway across the nightly `az aks stop`/start (D-025) not observed. Check after the next start: controller and proxy pods Running, Gateway Programmed, certificate still READY. | orchestrator | M3 close (after the first nightly stop/start with the edge installed) |
| ~~**Node capacity / cost.** The Envoy proxy pod stayed Pending (`FailedScheduling: Insufficient cpu`): node CPU requests were 1867m (98%) after the managed Prometheus add-on (about 430m, approx. from pod requests: `ama-metrics` 2×170m, `ama-metrics-node` 70m, ksm, targets). The cluster autoscaler scaled the system pool 1 → 2 (its max; new node `aks-system-10791802-vmss000003`), so a second node now runs whenever the cluster runs (**verified** from the events). Options: keep 2 nodes while running vs trim requests vs one larger node. **Fix in code (D-033, owner chose trim 2026-11-28):** CPU requests lowered for api, worker, Envoy proxy (50m each), EG controller and smoke Job (25m each); **Applied 2026-11-28 (verified):** no Pending pods, strict-TLS `/healthz` 200, smoke 15/15. **Measurement corrected:** container-request sums gave 1692m single-node (208m headroom) and matched the prediction exactly, but `kubectl describe node` (scheduler view, includes init containers and pod overhead) shows about 100m more per node, so single-node is about 1790m of 1900m (**about 110m headroom**; D-033 correction). **Scale-down:** the autoscaler reported `scaleDown: NoCandidates` with node 03 at 32% (emptyDir pods, AKS default `skip-nodes-with-local-storage`; **verified**). The owner approved a cordon and drain of node 03; all pods rescheduled onto node 02, none Pending, public `/healthz` 200 during and after (**verified**). Node removal: **verified** 2026-11-29 01:22 UTC: the autoscaler marked aks-system-10791802-vmss000003 toBeDeleted and the pool went to count 1; `kubectl get nodes` shows only vmss000002, no Pending pods, `kubectl describe node` CPU requests 1792m (94%), and smoke-20261128202223 passed 15/15 (smoke Job names carry the local time, EST, UTC−5; the removal time is UTC). Closes when the cluster runs on 1 node with all pods scheduled (no Pending).~~ Closed 2026-11-29. **Verified:** the autoscaler removed `aks-system-10791802-vmss000003` at 01:22 UTC (pool count 1); `kubectl get nodes` shows only vmss000002 with no Pending pods; `kubectl describe node` CPU requests 1792m (94%); `smoke-20261128202223` passed 15/15. Open follow-ups moved to the two rows below. | orchestrator; owner approves the apply | Closed (1 node, all pods scheduled, no Pending) |
| D-034 `safe-to-evict` annotations on api, worker and the Envoy proxy are **untested**: design-verified from EG v1.10.0 source and kustomize/kubeconform/checkov only. Closes when they are applied (owner-approved `kubectl apply -k`, one kustomization at a time, see D-034 Rollout), the proxy Deployment's pod template shows the annotation, and a later scale-down removes the underused node without a manual drain. | orchestrator | M3 close or the next scale-down, whichever comes first |
| Node size and requests before M-AI: about 110m CPU is unrequested on the single D2s_v6 node (scheduler view, D-033), likely not enough for the M-AI processor (its requests are not sized yet). Options: a larger node (D4s_v6, about double the cost), 2 nodes while running, or further trims. Closes when the owner picks one and it is recorded in `docs/decisions.md`. | owner decides (cost); orchestrator proposes | Start of M-AI |

Known gaps (M3, managed Prometheus infra, D-032):

| Gap | Owner | Close by |
|---|---|---|
| ~~Resource providers `Microsoft.Monitor`, `Microsoft.Dashboard` and `Microsoft.Insights` are NotRegistered (checked 2026-11-28). azurerm 5.x registers none, and ci-apply can't.~~ Closed 2026-11-28. **Verified:** `az provider register` for all three (owner-approved in chat, run by the orchestrator), then `az provider show` reports `Registered` for each. | owner (subscription change) | Closed before the main-env apply |
| ~~Managed RG creation untested: `azurerm_monitor_workspace` makes `MA_amw-gyazo-dev_centralus_managed` outside `rg-gyazo-dev`, while ci-apply has Contributor on `rg-gyazo-dev` only. Expected to work, since the Monitor resource provider creates that RG.~~ Closed 2026-11-28. **Verified:** apply run 46194847561 (as ci-apply) created `amw-gyazo-dev` and with it `MA_amw-gyazo-dev_centralus_managed`; Contributor on `rg-gyazo-dev` was enough. | orchestrator watches the apply | Closed at the first CI apply with the monitoring module |
| ~~Add-on auth without a role assignment untested: nothing grants the AKS metrics add-on rights on the DCR or workspace (none in Microsoft's sample). Confirm by checking that `ama-metrics` pods log no ingestion 403s and that `up{job=~".*gyazo.*"}` returns series in the workspace.~~ Closed 2026-11-28. **Verified:** `ama-metrics` pods Running and the workspace ingests the default jobs with no role assignment (`count by (job)(up)` shows node, cadvisor, kubelet, kube-state-metrics, networkobservability-cilium); `up{namespace="gyazo"}` = 1 for gyazo/api and gyazo/worker. | orchestrator | Closed at the first scrape after the apply |
| ~~Dashboard `serializedData` untested: the bare Grafana model is sent as the string, but the REST spec example shows only `<escapedDashboardJsonString>`. The service may expect a wrapper object, and the dashboard resource's availability in `centralus` is also unconfirmed (preview API `2025-09-01-preview`).~~ Format and region closed 2026-11-28. **Verified:** apply run 46194847561 created `gyazo-red-dev` and its `default` definition in `centralus`; the service accepted the bare model. | orchestrator | Closed at the first CI apply with the monitoring module |
| Dashboard rendering not checked: the RED panels need non-probe traffic (probes are excluded by design) and a look in the portal. **Data part done 2026-11-28 (verified via PromQL against `amw-gyazo-dev` after smoke traffic):** `http_requests_total` has series for `/upload` (2xx, 4xx), `/i/{image_id}` (3xx, 4xx), `/api/images/{image_id}` (2xx) and static (2xx, 4xx); `worker_jobs_total{result="ok"}` = 1; p95 ≈ 0.00975 s over 10m. So every RED panel has data. **Still open:** a visual check of `gyazo-red-dev` in the portal (the owner can confirm). | orchestrator; owner confirms in the portal | M3 close (portal check) |
| ~~Dashboard definition plan drift: the service rewrites `serializedData` (id, title, uid, version) on every write, so every plan showed an update.~~ Fixed in code (#30, D-032 amendment): body ignored, file hash triggers a replace. Closed 2026-11-28. **Verified:** apply run 46200838773 (0 added, 1 changed, the one-time hash update), then a re-plan reports "No changes. Your infrastructure matches the configuration." | orchestrator; owner approves the apply | Closed (re-plan after the apply shows **No changes**) |
| ~~Scraping through the `metrics-scrape` NetworkPolicy untested: it assumes PodMonitors are scraped by the `ama-metrics` ReplicaSet (`rsName: ama-metrics`, not host-network) in `kube-system`. The #28 images (main e88945a, build run 46191048494) are pinned by digest in this PR; 9100 listens only once the owner-approved `kubectl apply -k deploy/manifests` rolls them out, and the targets show down until then.~~ Closed 2026-11-28. **Verified:** after the owner-approved `kubectl apply -k deploy/manifests` and `deploy/manifests/monitoring`, PromQL against `amw-gyazo-dev` returns `up{namespace="gyazo"}` = 1 for job gyazo/api (pod api-5bd589664d-57xvm) and gyazo/worker (pod worker-5b69c486c5-bz2lk) under Cilium; `worker_jobs_total` is present with all five results at 0. | orchestrator | Closed (targets up in the workspace) |
| Ingestion cost not measured (D-031 estimate: $3–10/month, mostly the add-on's default targets). Record the workspace's ingested samples and cost after a few days. | orchestrator | M3 close |
