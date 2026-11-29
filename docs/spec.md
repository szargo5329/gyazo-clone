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
| No image retention policy: images are kept until teardown (storage soft-delete only). Screenshots often hold secrets, so decide how long images (and later overviews) live and enforce it (lifecycle rule or janitor). | orchestrator proposes, owner decides | M4 (janitor), and before M-AI stores any overview |
| Egress allows TCP 443 to any host (D-027); no FQDN-level restriction. Exfiltration path if a pod is compromised. | orchestrator proposes, owner decides (cost) | M4 threat review (Cilium FQDN policy or firewall) |
| ~~Cilium CIDR semantics untested: confirm the 443 rule does not allow in-cluster traffic (curl from the api pod to another pod/node IP on 443 must fail). Not run at the first deploy.~~ Closed 2026-11-27. **Verified:** Python socket connects from the api pod (`kubectl exec`): worker pod :443 and :8000, CoreDNS pod :443, node IP :443 and example.com:80 all TIMEOUT (dropped); blob storage :443 CONNECTED (control). | orchestrator | Closed in M3 |
| Residual: the AKS API server endpoint is reachable from pods on 443 (Cilium treats it as outside the cluster, so the 443-anywhere rule admits it). Pods hold no Kubernetes token (automount off; the workload identity token's audience is Entra only), so they can reach it but not authenticate. | orchestrator | M4 threat review |
| Image digests in `kustomization.yaml` are hand-pinned; pinning is not automated. (Digests exist in ACR. **Verified:** both pods pulled them at the first apply on 2026-11-27.) | orchestrator | M6 (ArgoCD) |
| No `ephemeral-storage` requests/limits on containers (emptyDirs have `sizeLimit` only). | orchestrator | M5 (Helm chart) |
| Label `app.kubernetes.io/managed-by: kustomize` becomes wrong when Helm takes over. | orchestrator | M5 |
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

### M3 — pending owner sign-off (evidence complete except 2 owner checks, 2026-11-29)
M3 work merged in PRs #13–#36 (last: ec2a481). Experiment write-up: [`experiments/01-kill-pod/results.md`](../experiments/01-kill-pod/results.md). Retro: [`docs/retro/m3.md`](retro/m3.md).

**Sign-off conditions:** M3 is signed off as "complete with gaps" when the owner has done the first two rows of the known-gaps table below: (1) an upload with the key from outside the cluster through the Azure LB, then a view of that link; (2) a look at dashboard `gyazo-red-dev` in the portal, confirming the RED panels render. Everything else in the table carries forward with its own trigger.

Evidence, by acceptance criterion ("Upload/view from internet; dashboard shows RED metrics; experiment write-up"). Every cluster change below was owner-approved in chat (short quotes in each bullet) and run by the orchestrator unless it says CI or owner-run.

**1. Upload/view from the internet**
- **Verified (2026-11-28): edge install and public exposure (D-028, D-029).** Owner approval: "Approved; steps 0-4". `deploy/edge/README.md` steps 0–4 ran as written; chart digests matched the README pins (gateway-crds-helm and gateway-helm v1.10.0, cert-manager v1.21.3). GatewayClass `eg` Accepted; Gateway `edge/public` Programmed=True on 172.169.202.160 (= `pip-gyazo-dev`); LoadBalancer Service events EnsuringLoadBalancer → EnsuredLoadBalancer with no `AuthorizationFailed` (D-029 binding).
- **Verified (2026-11-28): Let's Encrypt production certificate.** Owner approval: "Apply; trim to 1 node" (covered this apply and the D-033 trim). Before it, the staging certificate `gyazo-tls` was READY=True with issuer "C=US, O=Let's Encrypt, CN=(STAGING) Ersatz Emmer YR2", notAfter Jan 31 2027. `kubectl apply -k deploy/edge` created one CertificateRequest `gyazo-tls-2` (`letsencrypt-prod`), order valid; issuer "C=US, O=Let's Encrypt, CN=YR1", notAfter Feb 26 23:57:35 2027; `curl https://gyazo-dev-px0x8.centralus.cloudapp.azure.com/healthz` with full verification → 200.
- **Verified (2026-11-28): requests from the owner's machine through the Azure LB.** `http://…/i/x` → 308 to HTTPS; `/healthz` → 200; 12 `POST /upload` without a key → 10×401 (the api) then 2×429 (gateway rate limit, D-028); a chunked 10,551,297-byte body → 413 (gateway body cap); the api log shows the caller's real public IP on all 10 upload lines (`--forwarded-allow-ips` + `externalTrafficPolicy: Local`). Details in the M2 table rows above.
- **Verified (2026-11-28): full upload → view against the public HTTPS URL, from inside the cluster (D-030).** Smoke Job `smoke-20261128195641` passed 15/15 (upload 201, worker → ready, `/i/<id>` → 302 to a user-delegation SAS with identical bytes, tampered SAS 403), key read from Key Vault via CSI as `id-gyazo-smoke-dev`. Re-runs after later changes: `smoke-20261128200935` (after the D-033 trim) and `smoke-20261128202223` (after the node removal), both 15/15; `smoke-20261128210511` (15/15) was the experiment 1 pre-flight on the new `gyazo-smoke` image with `load.py`. Smoke Job names carry the local time (EST, UTC−5); other times here are UTC. Earlier: `scripts/smoke.py` through a port-forward 15/15 at the first AKS deploy (PR #22), which closed the Entra signing gap. The first in-cluster run (`smoke-20261128194033`, owner approval "Yes, run it") proved the CSI mount and network path and failed only on the then-staging CA, as expected.
- **Not shown (gap below):** an upload *with the key* from outside the cluster. The in-cluster smoke uses the public hostname but probably short-circuits the Azure LB (D-030, not observed), and the outside checks above sent no key.
- **Verified (2026-11-27/28): network and identity controls on AKS.** Cilium drops in-cluster 443 from the api pod (worker, CoreDNS, node IP all time out; blob storage connects); workload identity for api, worker and smoke (user-delegation SAS, queue access, CSI); images pulled by digest. See the M2 table rows above and D-027.

**2. Dashboard shows RED metrics**
- **Verified (CI, 2026-11-28): managed Prometheus infra (D-031, D-032).** Resource providers registered (owner approval "Yes, register them"; `az provider show` → Registered for Monitor, Dashboard, Insights). The owner approved the GitHub `apply` gate for runs 46194847561, 46197956096 and 46200838773. Apply run 46194847561 (as ci-apply) created `amw-gyazo-dev` with its managed RG, the worker's queue-reader role and dashboard `gyazo-red-dev` in `centralus` (bare model accepted); it failed partway on the Stopped cluster (lesson below) and completed in run 46197956096 (3 added, 2 changed, 0 destroyed) after aks-power start run 46197489968 (owner approval "Yes, start it and re-run the apply"). Run 46200838773 applied the dashboard drift fix; the re-plan reports "No changes".
- **Verified (PromQL against `amw-gyazo-dev`, 2026-11-28):** the add-on ingests with no role assignment (`count by (job)(up)`: node, cadvisor, kubelet, kube-state-metrics, networkobservability-cilium); `up{namespace="gyazo"}` = 1 for gyazo/api and gyazo/worker through the `metrics-scrape` NetworkPolicy; `worker_queue_depth` = 0 (a number, not NaN). After smoke traffic `http_requests_total` by route and status class has `/upload` 2xx/4xx, `/i/{image_id}` 3xx/4xx, `/api/images/{image_id}` 2xx, static 2xx/4xx; `worker_jobs_total{result="ok"}` = 1; p95 (`histogram_quantile`, 10m) ≈ 0.00975 s. So every RED panel has data.
- **Verified (2026-11-29): ingestion and cost measured.** `az monitor metrics list` on the workspace (`EventsPerMinuteIngested`, `ActiveTimeSeries`, `--interval PT1H --offset 6h`): EventsPerMinuteIngested average ≈ 7,035/min (max 17,638 during the experiments), ActiveTimeSeries average ≈ 17,884 (max 22,014). At the retail $0.16 per 10M samples ingested: ≈ 10.1M samples/day ≈ $0.16/day while running ≈ $4.9/month if 24×7, about half with the nightly stop; inside the D-031 estimate ($3–10/month). The price comes from the retail prices API (D-031); **not confirmed:** that this is the exact meter billed, and that one ingested "event" equals one billed sample.
- **Open (gap below):** nobody has looked at `gyazo-red-dev` in the portal. Experiment 1 took no dashboard screenshots.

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
| **Sign-off condition 1.** Upload with the key from outside the cluster (through the Azure LB, e.g. ShareX against the public URL) not recorded. The in-cluster smoke covers the full upload → view path against the public hostname but probably skips the LB (D-030); the outside checks sent no key. | owner (holds the key; ShareX) | Before M3 is signed off |
| **Sign-off condition 2.** Dashboard rendering in the portal not checked. Data for every panel exists (PromQL, 2026-11-28); the dashboard authenticates as the viewer, so the owner has to open `gyazo-red-dev` and confirm the panels render. | owner | Before M3 is signed off |
| Drain-free scale-down (D-034): the annotation is live on api, worker and the Envoy proxy (verified 2026-11-29), but no scale-down has yet happened without a manual drain. | orchestrator | Next scale-out/scale-down event, or M4 |
| cert-manager webhook (`failurePolicy: Fail`) and Envoy Gateway across the nightly `az aks stop`/start (D-025) not observed: controller and proxy pods Running, Gateway Programmed, certificate READY after a start. | orchestrator | First cluster start after a nightly stop (next working session); re-targeted from M3 close |
| Bootstrap drift: no clean re-plan of `infra/bootstrap` since the 2026-11-25 applies (bootstrap has no CI). | orchestrator (read-only plan) | Before M4 starts, or before the next bootstrap change |
| Api ingress NetworkPolicy: negative case untested on AKS (a non-proxy pod in `envoy-gateway-system` must be refused); only the positive path is verified (M2 table, D-028). | orchestrator; owner approves the test pod | M4 threat review; re-targeted from M3 close |
| Envoy Gateway and cert-manager images tag-pinned through the chart version, not by digest; `envoy-gateway-system` can move to PSA enforce `restricted` (server dry run: no warnings, 2026-11-28) but `namespaces.yaml` is unchanged (D-028). | orchestrator | M4 threat review; re-targeted from M3 close |
| Owner's Key Vault Secrets Officer role (assigned by hand 2026-11-27) is not in Terraform: codify it or record why it stays manual. | orchestrator proposes, owner decides (IAM) | M4 threat review, or before a second secret is added; re-targeted from M3 close |
| Only one registry may exist in `rg-gyazo-<env>` (AcrPush is RG-scoped, D-024); not enforced in code. | orchestrator | M4 threat review; re-targeted from M3 close |
| Node size and requests before M-AI: about 110m CPU unrequested on the single D2s_v6 node (D-033), likely too little for the M-AI processor. Options: D4s_v6 (about double), 2 nodes while running, further trims. | owner decides (cost); orchestrator proposes | Start of M-AI |
| Each api pod restart is a client-visible outage of about 2.5 s (verified, experiment 1); readiness doesn't gate traffic with one replica. Options: `preStop` sleep + probe tuning; 2 replicas + PDB. Closes when an option is applied and a 1a re-run shows the new window (results section 8, follow-ups 1–2). | owner decides (cost); orchestrator proposes | M5 (Helm); replicas + PDB with M5/M6 |
| Availability SLO blind spot: the api's `http_requests_total` recorded no 5xx while clients got Envoy 503s (verified, H1a.6). Measure the SLI at the edge (Envoy metrics or a synthetic probe). | orchestrator | M4 SLO work |
| Experiment method follow-ups (results section 8, items 4–8): Envoy panic threshold / outlier detection research, explicit `JOB_VISIBILITY_TIMEOUT`, scripted per-run PromQL capture and screenshots, `load.py` status polling, worker-kill staging and a mid-job kill for idempotency. | orchestrator (researcher for item 4); owner approves runs | M4 / experiment 3 (per item) |

Closed during M3 (summary; full evidence in the bullets above, the M1/M2 tables and the D-entries):

| Gap | Closed | Evidence |
|---|---|---|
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
