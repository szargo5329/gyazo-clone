# Decisions log

Format: context → decision → alternatives → why. Status: Proposed / Accepted / Superseded. Entries marked *verify* need a `researcher` check against current docs before implementation.

## D-001 Single-user demo scope — Accepted
- **Context:** Brief excludes login; the app still needs to prevent anonymous uploads to a public endpoint.
- **Decision:** One owner API key for `/upload`; `/i/*` public. Key in Key Vault, mounted via CSI driver.
- **Alternatives:** Entra ID login (feature creep, brief says no); fully open upload (abuse/cost risk).
- **Why:** Minimal auth that still demonstrates secret handling and path-based ingress policy.

## D-002 App stack: FastAPI + React (Vite), static files built into API image — Accepted
- **Alternatives:** Angular (user knows it, heavier), separate frontend service/Static Web Apps (another moving part).
- **Why:** One image, one deployment; frontend is not the point.

## D-003 Metadata in Table Storage, jobs in Storage Queue — Accepted
- **Alternatives:** Cosmos DB (cost/complexity), PostgreSQL Flexible Server (~always-on cost), Service Bus (richer, paid tier, overkill).
- **Why:** Same storage account as Blob → one identity, one RBAC scope, pennies. KEDA has a native Azure Queue scaler.

## D-004 Serve images via short-lived user-delegation SAS redirect — Accepted
- **Alternatives:** Stream through API (bandwidth/CPU on pods); public blob container (no control, guessable listing risk); account-key SAS (requires shared key).
- **Why:** Storage stays private, shared-key disabled, bytes go straight from Blob. User-delegation SAS is signed with an Entra token, revocable.

## D-005 Identity: workload identity for pods, GitHub OIDC → user-assigned managed identity for CI — Accepted
- **Why:** No long-lived secrets anywhere. Mirrors the AWS OIDC pattern from the previous project. Storage `shared_access_key_enabled = false`.
- **Note:** Terraform's azurerm backend and provider use Entra auth (`use_azuread_auth`) accordingly.

## D-006 Terraform state in Azure Storage via separate `bootstrap/` config — Accepted
- **Alternatives:** HCP Terraform (external dependency), local state (not reproducible/CI-usable).
- **Why:** Chicken-and-egg solved explicitly; bootstrap state is local and tiny.

## D-007 AKS networking: Azure CNI Overlay, public API server with authorized IP ranges — Accepted
- **Alternatives:** Kubenet (being retired), CNI flat (IP-hungry), private cluster (needs jumpbox/VPN — cost and friction; revisit with M8 runner).
- **Why:** Modern default, cheap, honest security trade-off documented.

## D-008 Ingress: Gateway API with Envoy Gateway + cert-manager — Accepted (researched 2026-11-20)
- **Context:** Community ingress-nginx retired March 2026. The AKS managed NGINX add-on loses Microsoft security patches in **November 2026**. The AKS App Routing *Gateway API* implementation (`approuting-istio`) is managed and Microsoft's new default. However:
  - It **cannot rate-limit**: the docs list this under limitations.
  - Its TLS needs Key Vault certificates + workload identity + an Azure DNS zone.
  - It runs about 4 always-on pods (istiod ×2 + gateway ×2), which is heavy on 2-vCPU nodes.

  Application Gateway for Containers bills several fixed hourly meters and has no native rate limiting.
- **Decision:** Gateway API (`Gateway` + `HTTPRoute`) implemented by **Envoy Gateway** (Helm, pinned), with TLS from **cert-manager**/Let's Encrypt.
  - Public `/i/*`.
  - `/upload` checks the API key **in the app** (FastAPI), plus a local per-path rate limit via `BackendTrafficPolicy`. No Redis needed.
- **Alternatives:**
  - App Routing Gateway API add-on: the fallback if rate limiting moves to "Later".
  - Traefik.
  - AGC: cost.
  - Managed NGINX: support ends this month.
- **Why:** Gateway API is the current Kubernetes standard (Ingress's successor). Envoy Gateway gives rate limiting and Let's Encrypt with a small footprint. This deliberately departs from the "prefer add-ons" convention for the reasons above.
- **Risks / to verify in M3:**
  - Exact `BackendTrafficPolicy` local-rate-limit YAML.
  - Gateway API CRD ownership: don't enable the AKS managed Gateway API CRDs alongside the chart's.
  - Pin the Envoy Gateway, Gateway API CRD and cert-manager versions together.

## D-009 Observability: kube-prometheus-stack + OTel Collector + Tempo + Loki, self-hosted — Accepted
- **Alternatives:** Azure Managed Prometheus/Grafana + App Insights (less to run, more Azure-specific, cost per GB).
- **Why:** Portable skills, full control for experiments, no per-GB ingest bill. Trade-off: we operate it.

## D-010 Ansible: optional M8 self-hosted GitHub runner VM in the VNet — Accepted (cuttable); superseded by D-042 (M8 required)
- **Why:** Gives Ansible genuine OS-level work (packages, runner service, hardening) and enables private-network CI later. Run from WSL (Ansible control node doesn't run natively on Windows).

## D-011 DNS / TLS: public IP DNS label + Let's Encrypt HTTP-01 — Accepted with risk (researched 2026-11-20)
- **Decision:** `<label>.centralus.cloudapp.azure.com`.
  - Create the public IP with `domain_name_label` **in Terraform** and point the gateway's LoadBalancer Service at it (`azure-pip-name` + `azure-load-balancer-resource-group` annotations; by name rather than `azure-load-balancer-ipv4`, so the control plane's PIP-scoped grant is enough, see D-021), so the hostname survives cluster rebuilds.
  - cert-manager uses an HTTP-01 challenge through the same Gateway.
- **Risk:** Let's Encrypt allows 50 certs per registered domain per week, shared globally. In 2024 `*.cloudapp.azure.com` users hit shared limits after Public Suffix List changes, and the current status is unconfirmed.
  - Develop against the **staging** issuer, request production once, and keep the cert Secret.
- **Fallback:** buy a cheap domain + Azure DNS zone.
- **Why:** no domain purchase, and fully automated TLS.

## D-012 CI identities: read-only plan identity, separate apply identity — Accepted
- **Context:** The PR workflow runs `terraform plan` with GitHub OIDC on `pull_request`. The workflow and Terraform code come from the PR branch, so anyone able to open a same-repo PR can influence what runs with the Azure token. The federated subject for PRs (`repo:<owner>/gyazo-clone:pull_request`) can't be pinned to a branch. Fork PRs get no OIDC token.
- **Decision:** Two user-assigned managed identities.
  - `id-gyazo-ci-plan`: Reader on the RG plus Storage Blob Data Reader on the state container. Its subject is a GitHub Environment `plan` (`...:environment:plan`). Plan runs with `-lock=false`.
  - `id-gyazo-ci-apply`: write roles. Its subject is pinned to `ref:refs/heads/main`, or a protected `apply` environment with required reviewers.
- **Alternatives:** One Contributor identity for both (simplest; a malicious PR could change infra). `pull_request_target` (runs base-branch code, but checking out PR code with secrets is a known foot-gun).
- **Why:** The worst a PR can do with the plan identity is read. Writes only happen from `main` after review. Found by the reviewer agent on PR 1.
- **Update (2026-11-21):** GitHub's OIDC `sub` claim now embeds immutable IDs: `repo:<owner>@<owner_id>/<repo>@<repo_id>:environment:<env>`. The first CI plan failed with AADSTS700213 until the federated credentials matched. This is stronger than name-based subjects, because a deleted and re-created repo with the same name gets a new ID.

## D-013 Region centralus, nodes Standard_D2s_v6 — Accepted (supersedes eastus2)
- **Context:** The free trial couldn't raise quota. After upgrading to pay-as-you-go: 10 vCPUs per region. DASv5/DSv5/Dv5 are at 0, and DASv5 requests are declined in eastus2 ("high demand"). Dsv6 has 10, but Dsv6 sizes are `NotAvailableForSubscription` in eastus2 and westus2.
- **Decision:** `centralus` with `Standard_D2s_v6` (2 vCPU, 8 GB).
- **Alternatives:** eastus/westus3 (also available, no advantage); a support ticket for DASv5 in eastus2 (days of delay); a single 4-vCPU node on the trial (no upgrade surge, no room to scale).
- **Why:** Available today with no ticket. 10 vCPUs covers 2 nodes + upgrade surge + KEDA burst. Latency is irrelevant for a demo.
- **Superseded in part by D-037** (node size now Standard_D4s_v6). With D4 nodes, 10 vCPUs no longer covers 2 nodes + upgrade surge (2×4 + 4 = 12); see D-037 known gaps.

## D-014 No dedicated security agent — Accepted
- **Context:** Security matters across every milestone (IAM, network exposure, secrets, supply chain).
- **Decision:** Security stays the **first** priority of the `reviewer` agent, backed by deterministic tools (Checkov, gitleaks, actionlint, later Trivy) and the human plan gate. Threat model lives in `docs/security.md`.
- **Alternatives:** A separate `security-reviewer` agent on every PR.
- **Why:** Almost every change in this repo *is* security-relevant (IAM, network, identity), so a second reviewer would read the same diff with the same model and mostly duplicate findings at double the cost. Scanners give the independent check. Revisit if the reviewer starts missing security issues, or reviews get long enough that security gets crowded out. The retro is where that gets decided.

## D-015 Storage table managed via azapi (ARM) instead of azurerm — Accepted
- **Context:** `azurerm_storage_table` (v5) reads table ACLs through the **data plane** (`Exists`/`GetACLs`). The CI plan identity is Reader-only by design (D-012), so `terraform plan` failed with a 403. The researcher confirmed in the provider source that container and queue reads go through ARM only. The table holds image IDs, and an ID is a capability to view an image, so data-plane read on it means reading every image.
- **Decision:** `azapi_resource` of type `Microsoft.Storage/storageAccounts/tableServices/tables` (an ARM GET, which Reader covers). Migrated with root-module `removed { destroy = false }` + `import`, because child-module imports need Terraform 1.16 and we pin 1.15.8. The ARM ID is unchanged, so the existing role assignments are untouched. The migration blocks were applied on 2026-11-21 and deleted in the follow-up PR (`infra/m1-followups`).
- **Alternatives:**
  - Give ci-plan Storage Table Data Reader: lets PR-triggered code read every image ID.
  - `terraform state rm` + `import`: imperative, not visible in a reviewed plan.
  - Create the table at app startup: drift, and the app would need account-level rights.
- **Why:** keeps the plan identity unable to read app data. The cost is one extra provider (azapi, Microsoft's ARM provider).

## D-016 Destroy/replace guard in CI — Accepted
- **Context:** After the table migration, the reviewer asked that safety not depend on a human spotting a destroy in a plan summary.
- **Decision:**
  - `apply.yml` fails the plan job if the saved plan deletes or replaces anything, so the Approve button never appears.
  - The only way through is a manual `workflow_dispatch` run with the `allow_destroy: true` input, for deliberate teardown.
  - `pr.yml` only warns, because a PR may legitimately propose a destroy, and the human reviews it.
  - Detection uses `terraform show -json` + `jq` on `change.actions` containing `delete`, which covers both delete and replace.
- **Alternatives:**
  - A repo variable to allow destroys: it's persistent and easy to forget to turn off.
  - Treating any manual run as allowed: too easy.
  - Rely on human review only: humans miss things in long plans.
- **Trade-off:** Checkov's SLSA rule CKV_GHA_7 forbids `workflow_dispatch` inputs, so it's skipped inline with a reason. The input never reaches Terraform; it only unblocks the guard.

## D-017 Cost budget created manually, outside Terraform — Accepted
- **Context:** The project runs for about a week, then is torn down. A spend alarm must exist before any billable compute (AKS, M3) is created.
- **Decision:** A $50/month budget with an email alert at 50% of actual spend, created by the owner in the Azure portal at billing-account scope. It is **not** in Terraform and is not destroyed by teardown. Billing-account scope means it is account-wide: it also counts any non-project spend on the account. Recipient: the owner. Only one threshold (50%) exists today; a 90-100% threshold would give a later warning and should be added in the portal.
- **Alternatives:**
  - `azurerm_consumption_budget_subscription` in bootstrap: reproducible, but the CI identities have no subscription-scope rights, so it would be human-applied anyway and gains no automation benefit. (Putting it in the main config instead would mean teardown deletes the alarm.)
  - `azurerm_consumption_budget_resource_group` in the main config: misses spend outside `rg-gyazo-dev` (state account, AKS node resource group `MC_*`).
- **Trade-off:** Not reproducible from code, so it's recorded here and checked by hand. A budget only alerts; it never stops spending. The manual stops are `az aks stop` (which does not halt disk, ACR, storage or public IP costs) and the documented teardown.
- **Verify:** Portal → Cost Management → Budgets shows the $50 budget and its alert recipient.

## D-018 Terraform checks required on `main` — Accepted
- **Context:** In the M1 closeout review, `main` required only detect, actionlint, checkov and gitleaks. A PR breaking `terraform fmt`/validate/tflint or the dev plan could still merge.
- **Decision:** Also require `terraform fmt / validate / tflint` and `terraform plan (dev)` (repo setting, 2026-11-21; names must equal the job `name:` fields in `pr.yml`).
- **Alternatives:**
  - Keep them optional and rely on review: the reviewer sees the result, but nothing stops a merge.
  - Require the python and web jobs too: deferred until `app/` exists (M2): until then they only ever skip, so requiring them adds nothing.
- **Trade-off:** GitHub counts a job skipped by a job-level `if` as passing. The plan job skips when `AZURE_TENANT_ID` is missing, so deleting that variable would make the required plan check pass silently. Accepted for a solo demo; the variable is checked by the first PR plan after any settings change.

## D-019 One SAS code path, two signing keys (local Azurite vs Azure) — Accepted
- **Context:** `GET /i/<id>` redirects to a user-delegation SAS (D-004). Azurite can't issue Azure-compatible user-delegation keys, and its OAuth mode needs HTTPS plus hand-made tokens (azure/azurite#2412, still open). Shared keys are disabled in real Azure.
- **Decision:** The API always builds the URL with `generate_blob_sas`. `STORAGE_AUTH_MODE=key` (local only) signs with Azurite's public dev key; `STORAGE_AUTH_MODE=entra` (the default) signs with a user-delegation key from `DefaultAzureCredential`, cached for 1 hour and refreshed 10 minutes early. SAS is read-only, ≤ 5 minutes (enforced in config), with a 1-minute clock-skew allowance. Separate internal and browser-facing blob endpoints, because the browser follows the redirect.
- **Alternatives:**
  - Azurite `--oauth basic` with a self-signed cert and fake tokens: fragile, still not the real Entra path.
  - Develop against real Azure storage: needs a login and costs money, and every developer needs data-plane roles.
- **Trade-off:** The `entra` branch's signing shape (key caching, refresh, `skoid`/`sktid`, TTL) is unit-tested against a stubbed key service, but the real Entra call (user-delegation key with the Storage Blob Delegator role) is **untested** until it runs in AKS (M3).

## D-020 M2 runtime, encoding and CI choices — Accepted
- **Runtime pins:** Python 3.13 (azure-data-tables 12.7.0 doesn't yet list 3.14), Node 24 (vitest 5 needs ≥ 22.12), Azurite `3.38.0` with `--skipApiVersionCheck --loose`. Docker base images are pinned by tag; digests and image scanning come in M3.
- **Queue encoding:** Base64 text. Both clients set `TextBase64EncodePolicy` explicitly; the worker has no SDK decode policy and base64-decodes each message itself in `parse_message`. The SDK's own default is no encoding; Base64 matches Azure Functions and the portal, and KEDA only counts messages. **Gotcha found in review:** `QueueServiceClient.get_queue_client()` silently drops `message_encode_policy`, so the first version sent plain text despite "pinning". Both sides now build `QueueClient` directly, regression tests assert the policy on each client, and the worker decodes per message (a bad message is dropped alone, instead of failing the batch).
- **Worker failure handling:** `handle()` never raises. An invalid image is marked `failed` immediately; any other error (download, processing, thumbnail write, table write) is retried via the visibility timeout; after 5 dequeues the job is marked `failed` and deleted. A job dequeued more than 5 times is retired *before* any work, which covers jobs that crash the process (OOM) without a Python exception. Processing is idempotent (thumbnail overwrite, entity merge), because delivery is at-least-once. Decompression bombs: a hard 40 MP cap read from the header, before decoding (Pillow alone only warns up to 80 MP).
- **Upload guard:** key, `Content-Length` presence (411) and size (413) are checked in middleware from headers alone, because multipart bodies are parsed and spooled before route dependencies run. The owner key must be ≥ 16 characters, or startup fails. A SAS-signing failure (e.g. Entra unreachable) returns 503, not 500.
- **Sync SDK clients:** FastAPI runs `def` routes in a threadpool. Async clients would add aiohttp for no gain at this scale.
- **CI:** a new `e2e (compose + smoke)` job builds both images and runs `scripts/smoke.py` against Azurite + API + worker. Checkov now also scans Dockerfiles; `CKV_DOCKER_2` (HEALTHCHECK) is skipped inline, because Kubernetes uses probes. Gitleaks allowlists only Azurite's public dev key (`.gitleaks.toml`).
- **Required checks (retro rule):** `python lint / test`, `web lint / test / build` and `e2e (compose + smoke)` become required on `main` once this PR is green. They always run now that `app/` exists.

## D-021 AKS cluster shape (M3) — Accepted (researched 2026-11-24)
- **Context:** M3 creates the first billable compute. The cluster must run the API and worker with workload identity (D-005), pull from the Basic ACR, read the owner key from Key Vault, and expose one public gateway (D-008, D-011), at the lowest cost that still shows real platform practice. Argument names were checked against azurerm 5.14.0 with `terraform validate`.
- **Decision** (`infra/terraform/modules/aks`):
  - **Control plane:** `aks-gyazo-<env>`, **Free** tier, Kubernetes **1.36**, `automatic_upgrade_channel = "patch"`, `node_os_upgrade_channel = "NodeImage"`. 1.36 is offered in centralus (**verified** 2026-11-24 with `az aks get-versions`: patches 1.36.0–1.36.5).
  - **Network (D-007):** Azure CNI **Overlay**. Pod CIDR `10.244.0.0/16`, service CIDR `10.0.0.0/16`, DNS `10.0.0.10`. These overlap neither the VNet `10.20.0.0/16` nor each other. Outbound goes through the standard load balancer. No custom subnet NSG: AKS manages the node NSG and opens exactly the ports of each LoadBalancer Service (this resolves the M1 "deferred to M3" note on `snet-aks`).
  - **Identity and access:** OIDC issuer + workload identity on. The api/worker UAMIs get federated credentials for `system:serviceaccount:gyazo:api` and `system:serviceaccount:gyazo:worker`. The Key Vault Secrets Store CSI add-on is on, with rotation. **Local accounts are off, with Entra ID auth + Azure RBAC** and no admin groups (azurerm 5.14 still needs `tenant_id` in the block). The owner gets *Azure Kubernetes Service RBAC Cluster Admin*, and ci-plan gets *Azure Kubernetes Service Cluster User Role*, both at RG scope, from `infra/bootstrap` (PR #14).
  - **Apply order:** bootstrap PR #14 must be **applied before this config's first apply**. Bootstrap also adds the ci-apply ABAC allowlist entries. Without them, the three new role assignments (two Network Contributor, one AcrPull) are denied partway through the apply, and the destroy guard (D-016) then blocks the cleanup.
  - **ci-plan Cluster User Role:** ci-plan gets *Azure Kubernetes Service Cluster User Role* at RG scope (bootstrap PR #14).
    - *Why:* the azurerm refresh of the cluster calls the `listClusterUserCredential` POST, which Reader doesn't include, so PR plans would fail with a 403.
    - *Condition:* this is safe **only** while local accounts are disabled and Azure RBAC is on. Then the returned kubeconfig is Entra-only and grants no in-cluster rights by itself. With local accounts on, the same call returns a usable static credential. A lifecycle `precondition` in `modules/aks` asserts `local_account_disabled = true`.
  - **Run command off:** `run_command_enabled = false`. `az aks command invoke` goes through ARM and so bypasses the authorized IP ranges.
  - **API server authorized IPs are managed outside Terraform.** The cluster is created with `["0.0.0.0/32"]` (AKS's value for "only the cluster's own outbound IP"). After that, the owner runs `az aks update --api-server-authorized-ip-ranges <ip>/32`, and Terraform ignores the attribute (`ignore_changes`). This keeps the owner's home IP out of a public repo and out of CI, and CI applies don't reset it.
    - *Runbook:* because the ranges live outside Terraform, check them after each apply with `az aks show -g rg-gyazo-dev -n aks-gyazo-dev --query apiServerAccessProfile`. If the ranges are cleared, the API server becomes reachable from anywhere (Entra auth + Azure RBAC still apply).
  - **Nodes:** one autoscaled **system** pool, `Standard_D2s_v6` (D-013), min 1 / max 2 (variables), max surge 1, no zones, **managed** 64 GB OS disk (Dsv6 has no ephemeral OS disk support; the default is 128 GB). `temporary_name_for_rotation = "systemtmp"`, so changes to immutable pool properties rotate through a temporary pool instead of replacing the cluster. `max_pods = 250` (the overlay default, set explicitly). KEDA (M4) scales pods; the cluster autoscaler scales nodes, capped at 2 for cost.
  - **Control-plane identity:** user-assigned `id-gyazo-aks-<env>` with **Network Contributor** on the `snet-aks` subnet and on the gateway public IP (both `principal_type = ServicePrincipal`; the cluster `depends_on` both grants). The kubelet identity gets **AcrPull** on the registry. These roles are allowlisted for ci-apply in bootstrap.
  - **Gateway public IP (D-011):** `pip-gyazo-<env>`, Standard, Static, label `gyazo-<env>-<suffix>`, zone-redundant (zones set explicitly so a server-side default can't show up as a replacement). It lives in `modules/network`, in `rg-gyazo-<env>`, so the hostname survives cluster rebuilds.
  - **Network policy:** Azure CNI Powered by Cilium on overlay: `network_data_plane = "cilium"` + `network_policy = "cilium"`. `advanced_networking` (ACNS) is left unset because it's paid.
    - *Alternatives:* Azure NPM (Linux NPM retires 2028-09-30); Calico (the fallback if Cilium causes problems); no network policy (weak posture, pods can reach each other freely).
    - *Consequences:* changing the dataplane later reimages every node, and some network-profile changes force cluster replacement. No FQDN or L7 policy (those are ACNS-only). For in-cluster traffic, write policies with `namespaceSelector` + `podSelector`, not `ipBlock`. Policies don't apply to `hostNetwork` pods. The Cilium agent takes roughly 200-400 MiB per node (estimate, to be checked with `kubectl top` after apply).
    - *Sources:* learn.microsoft.com/azure/aks/use-network-policies, learn.microsoft.com/azure/aks/azure-cni-powered-by-cilium (researcher, 2026-11-24).
  - **ACR:** pinned to `role_assignment_mode = "LegacyRegistryPermissions"`. The ABAC "repository permissions" mode ignores AcrPull and is slated to become the default.
- **Review rule (IAM):** Network Contributor (newly allowlisted for ci-apply) may be assigned **only** to the AKS control-plane UAMI, and **only** at the `snet-aks` and gateway-PIP resource scopes. Never at RG scope, and never to the api/worker identities. The ci-apply ABAC condition can't enforce a scope narrower than the RG, so the reviewer enforces this on every diff. The same rule is a comment next to both assignments in `modules/aks`.
- **Review rule (in-cluster RBAC, M3+ manifests):** never create a `RoleBinding` or `ClusterRoleBinding` to `system:authenticated` or to broad Entra groups. Azure RBAC and Kubernetes RBAC are additive. Every Entra principal that can fetch a kubeconfig (including ci-plan through its Cluster User Role) authenticates as `system:authenticated`, so it would gain those in-cluster rights.
- **Alternatives:**
  - Standard tier (~$73/month, SLA): no value for a one-week demo.
  - Private cluster: needs a jumpbox/VPN (D-007).
  - Authorized IPs in tfvars or a CI secret: the IP lands in a public repo or gets reset by every CI apply.
  - Separate system and user pools: twice the minimum node cost.
  - Ephemeral OS disk: not supported on Dsv6.
  - System-assigned control-plane identity: can't be granted Network Contributor before the cluster exists, so creating the cluster would race the grant.
  - Network Contributor at RG scope in bootstrap: much broader than needed.
  - A custom role with only `subnets/join` + `publicIPAddresses/join`: tighter, but needs a custom role definition and a new allowlist entry. Revisit if the review rule proves hard to hold.
- **Why:** cheapest shape that still demonstrates workload identity, Entra-only cluster access, KV CSI, an autoscaler and managed upgrades.
- **Cost (re-checked 2026-11-24):**
  - **Per node:** about $3/day.
    - D2s_v6 at $0.114/h ≈ $2.74/day (**verified**: Azure retail prices API, researcher).
    - 64 GB Premium SSD OS disk ≈ $0.3/day (**unverified**).
  - **Fixed:** about $0.85/day.
    - Standard load balancer ≈ $0.6/day (**unverified**).
    - Two Standard public IPs (gateway + AKS outbound) ≈ $0.24/day (**unverified**).
  - **Total:** about $4/day with 1 node, always on. The Free control plane costs nothing. `az aks stop` saves node compute only. The public IPs (gateway + AKS outbound), the load balancer, disks, ACR and storage keep billing (D-017).
- **Risks:**
  - Microsoft Learn says system pools should have ≥ 2 nodes for resilience. Min 1 conflicts with that guidance, and is accepted for cost. Upgrades surge to 2.
  - The PIP-scoped Network Contributor grant is **untested until the first gateway Service (M3)**; it is inferred, not verified. If the cloud provider looks the IP up by address (`azure-load-balancer-ipv4` + `azure-load-balancer-resource-group`), it may need to list public IPs at RG scope. Mitigation: reference the IP by name (`service.beta.kubernetes.io/azure-pip-name`, a direct GET) in the M3 gateway Service. If that still fails, a broader grant is a **new owner decision**: the review rule above forbids RG scope as-is.
    - **Correction (2026-11-27):** referencing the IP by name is **not** a direct GET. In cloud-provider-azure release-1.36, `reconcilePublicIPs` lists public IPs in the PIP's resource group unconditionally, and `getPublicIPAddress` reads from a per-RG list cache, so the PIP-scoped grant alone would 403 on the list. Owner decision: the control-plane UAMI also gets a custom read-only role at RG scope (D-029). The Network Contributor review rule above is unchanged.
  - Encryption at host is off (checkov CKV_AZURE_227 skipped). It needs the `EncryptionAtHost` subscription feature registration, which is a subscription change. **Residual risk:** the node temp disk and caches (`emptyDir`, where uploads may buffer) are **not** host-encrypted. Only the managed OS disk has platform encryption.

## D-022 AI screenshot overview is core scope, after M4 — Accepted
- **Context:** The spec listed M-AI (a vision-model description per screenshot) as an optional "Later" stretch after M6. The owner decided on 2026-11-25 that the project shows cloud infrastructure *integrated with AI*, so the AI step is part of what's being demonstrated.
- **Decision:** M-AI becomes a milestone after M4, with requirements in `docs/spec.md` → "AI overview": an eval suite gating CI, privacy and retention decisions, caching and a cost metric, plain-text rendering, and a model-down failure experiment (experiment 5). The model, hosting and region stay open until M-AI starts, when the researcher compares them. The preference is a model hosted in our subscription, called with workload identity.
- **Alternatives:**
  - Keep it in "Later": that undersells the AI integration the project is meant to show.
  - Put it before M4: it needs the queue worker (the pluggable processor) and traces to measure latency, and those land in M4.
  - Put it after M6: it would then ship on GitOps, but it would come last, when time is shortest.
- **Trade-off:** It adds 2–3 days, plus model spend under the $50 budget. Eval runs in CI cost money on every prompt change, so each run is capped. Model access for CI needs a new IAM role, which the owner approves.

## D-023 App-security review: reviewer checklist plus `/security-review` on app PRs — Accepted
- **Context:** The reviewer's checklist covered secrets, IAM, network exposure and cost, but had no app-level items. M-AI (D-022) adds untrusted model output to a page that holds the owner key in `localStorage`. The owner asked whether a separate security agent was needed (2026-11-25) and approved this instead.
- **Decision:**
  - The reviewer gets item 3a "App security": untrusted input, auth and disclosure per route, XSS/CSP and text-only rendering, injection/SSRF, SAS scope, prompt injection, dependencies and images (M3 timing), and rejected-case tests.
  - For changes under `app/` and the M-AI processor, the orchestrator also runs the built-in `/security-review`. Its summary goes in the PR, and each finding is fixed or recorded here or in a known-gaps table.
- **Alternatives:**
  - A separate security agent on every PR: one more round trip, mostly wasted on infra-only PRs that the reviewer already checks for IAM and secrets.
  - The reviewer alone: no second, differently built pass on the code paths that handle untrusted input.
  - `/security-review` only at milestone close: findings would arrive after merge, when they cost more to fix.
- **Trade-off:** One extra step on app PRs. The checklist is **untested** until the next app PR uses it.

## D-024 CI image push identity — Accepted
- **Context:** M3 needs CI to build the app images and push them to ACR (`role_assignment_mode = "LegacyRegistryPermissions"`, D-021). No CI identity can push today: ci-plan is read-only, and ci-apply's ABAC condition can't grant itself or other CI identities anything.
- **Decision:** A third user-assigned identity `id-gyazo-ci-push` in `infra/bootstrap`.
  - **Trust:** federated credential `github-environment-push`, subject `repo:<owner>@<id>/<repo>@<id>:environment:push`. Jobs that declare an environment get the `:environment:<name>` subject even when triggered by `push` or `schedule`.
  - **GitHub environment `push`:** main-only deployment branch policy, no reviewers. Configured in GitHub repo settings, not Terraform (an unmanaged control). Created before the bootstrap apply, because GitHub auto-creates a rule-less environment the first time a workflow names it. **Verified:** `gh api .../environments` on 2026-11-26 shows `push` and `aks-power` with the custom branch policy `main`.
  - **Role:** **AcrPush** (pull + push, no delete), the documented CI push role in Legacy mode. The Repository Writer roles only apply in ABAC repository-permissions mode.
  - **Scope:** `rg-gyazo-<env>`, not the registry. Bootstrap runs before the main config creates the ACR on a rebuild, so a registry-scoped data lookup would break ordering. The RG holds exactly one registry.
  - **Review rule:** only one registry may exist in `rg-gyazo-<env>`; a second one would be pushable by CI. Not enforced in code: tracked as an M3 known gap (tighten to registry scope or add a check before M3 closes).
  - The ci-apply ABAC condition now excludes all four CI identities, so ci-apply can't widen ci-push.
- **Alternatives:**
  - ACR admin user: rejected, a shared long-lived secret (D-005).
  - Service principal with a client secret: rejected, a long-lived secret.
  - Reuse ci-apply: rejected. Apply's identity would become a registry writer, and every image push would need the human apply gate.
  - Registry-scoped assignment: tighter, but breaks bootstrap-before-main ordering on a rebuild (see Scope).
- **Why:** no secrets, the smallest built-in role that can push, and image pushes from `main` don't wait for the apply approval.
- **Trade-off:** any workflow on `main` that uses the `push` environment can push (and overwrite tags) in the registry. Tag immutability and image signing are not in scope. Mitigation: the cluster deploys by digest (the kustomization pins `@sha256:`), so overwriting a tag doesn't change what runs. A PR merged to `main` can still push a new image, which is why merges need review.
- **Open items:**
  - `az acr login` may also need a control-plane read role on the registry. **Untested**; no extra role added. The first live push run decides, and any added role is recorded here. To avoid needing one, `build.yml` skips the ARM lookup: it exchanges the Entra token for an ACR refresh token at `https://<registry>.azurecr.io/oauth2/exchange` (the documented ACR AAD flow) and runs `docker login` with it. Fallback if that fails: Reader on the registry.
  - Live OIDC login and push: **untested** until the push workflow runs.
  - **Amendment 2026-12-05:** live push **verified** in M3: build runs 46189147068, 46191048494 and 46212944836 on `main` pushed images that the pods then pulled (`docs/spec.md`, M2 table, Trivy row). No extra control-plane role was added.

## D-025 Nightly AKS stop via scheduled workflow — Accepted
- **Context:** The cluster costs about $4/day with one node, always on (D-021). Stopping it by hand when idle depends on remembering to. The budget (D-017) only alerts, it never stops spending.
- **Decision:** A scheduled GitHub Actions workflow stops the cluster nightly (and a manual dispatch can start it), using a fourth identity `id-gyazo-ci-aks-power` from `infra/bootstrap`.
  - **Trust:** federated credential `github-environment-aks-power`, subject `...:environment:aks-power`. Environment `aks-power`: main-only deployment branch policy, no reviewers (configured in GitHub).
  - **Role:** custom `gyazo AKS start-stop (<env>)`, defined and assignable only at `rg-gyazo-<env>`, with exactly `managedClusters/read`, `managedClusters/start/action` and `managedClusters/stop/action`. No data actions, so no credential or in-cluster access.
  - **Scope:** RG, so the grant survives a cluster rebuild. It covers only clusters in that RG.
  - The ci-apply ABAC condition excludes this identity too.
- **Alternatives:**
  - Azure Automation runbook: 500 free job-minutes/month, but a new resource plus more IAM (its own identity and role).
  - Logic App: also a new resource and identity, for one API call.
  - *Azure Kubernetes Service Contributor Role* (built-in): too broad, it also allows cluster update and delete. No built-in role is narrower.
  - An agent on standby: rejected. Agents only exist inside a session, and every cloud change would need approval anyway. Deterministic automation is the right tool.
- **Why:** no new Azure resources, no secrets, and the narrowest possible role.
- **Trade-offs:**
  - GitHub cron is best-effort (runs can be delayed or dropped) and is disabled after 60 days without repo activity in public repos.
  - Stopping saves node compute only. Disks, the two Standard public IPs, the load balancer, ACR and storage keep billing.
  - AKS allows a cluster to stay stopped for at most 12 months.
  - Admission webhooks with wildcard rules can block a stop.
  - Allow 15–30 minutes between a stop and the next start.
- **Open items:**
  - ~~`operationresults/read` may be needed~~ Not needed. **Verified:** scheduled stop run 46034881155 (2026-11-27, about 10 hours after the 06:17 UTC cron time; GitHub cron is best-effort) left the cluster `Stopped`, and `workflow_dispatch` start run 46049852772 brought it back to `Running`, with no 403 on either.

## D-026 Image build, scan and supply-chain pins (M3) — Accepted
- **Context:** M3 deploys the first images to AKS. The M2 gap said base images were pinned by tag only and nothing scanned them. In March 2026 the `aquasecurity/trivy-action` tags 0.0.1–0.34.2 were force-pushed to malicious commits (CVE-2026-33634), so how the scanner itself is pinned matters too.
- **Decision:**
  - `build.yml` builds both images on every PR and on `main`, and scans them with Trivy (action pinned to the commit SHA of the immutable release v0.36.0, Trivy binary pinned to v0.76.2, never `latest`). The gate fails on **fixable** HIGH/CRITICAL vulnerabilities (`ignore-unfixed`).
  - PR runs get no Azure token. On `main`, a separate job in the `push` environment loads the exact scanned image and pushes it, tagged with the commit SHA (D-024). Deployments pin the digest, not the tag.
  - Base images are pinned `tag@sha256:digest`. Dependabot (`docker` ecosystem) refreshes digests and patch versions; node majors and Python minors/majors are ignored and done by hand.
  - The runtime stage runs `apt-get upgrade` and uninstalls pip.
  - **Required checks on `main`:** `image build + scan (api)` and `image build + scan (worker)`, added to the ruleset after their first run produces the names. The workflow has no path filter, so the checks always report and can't hang. The `push to ACR` jobs never run on PRs, so they are not required.
- **Why:**
  - The first local scan found 5 fixable HIGHs per image, none in our own dependencies: pip's vendored urllib3, msgpack and pkg_resources (setuptools) in the base image, plus Debian `libzstd1` (fixed in `deb13u1` but not yet in the official python image). The app runs from the uv virtualenv and never calls pip, so removing pip shrinks the attack surface instead of adding an ignore entry. **Verified (local, 2026-11-26):** after the fix both images scan clean (exit 0), `python -m pip` is absent, and `import gyazo_api.main` / `import gyazo_worker.processor` succeed in the images.
- **Alternatives:**
  - `.trivyignore` the pip findings: hides real code that ships in the image.
  - Wait for the upstream base image rebuild: blocks M3 on someone else's schedule; Dependabot catches up later anyway.
  - Distroless or Chainguard base images: fewer packages, but a bigger change to M2's tested images; revisit in M5.
  - Trivy from a digest-pinned container instead of the action: slightly more hardened; the immutable-release SHA pin is enough here.
- **Trade-offs:**
  - `apt-get upgrade` means the digest pin no longer fully determines the image; the apt layer depends on build day. Accepted for the CVE gate; Dependabot digest bumps make the step a no-op over time.
  - A required scan is a moving target: a newly published CVE or a Trivy DB outage can block unrelated PRs. Mitigation: a digest-bump PR, or a dated `.trivyignore` entry recorded here.
  - `ignore-unfixed` hides unfixed CVEs. A periodic full report is a known gap.
- **Untested:** the whole workflow on GitHub runners (first PR run), and the push job (first `main` run; needs the D-024 bootstrap apply and the `push` environment's `AZURE_CLIENT_ID`).

## D-027 First Kubernetes manifests: pod security, network policy, secret mount, image pins (M3) — Accepted
- **Context:** M3 deploys the api and worker to AKS for the first time, as raw manifests applied with `kubectl apply -k deploy/manifests` (Helm replaces them in M5). The choices here become the baseline the Helm chart must keep.
- **Decision:**
  - **Pod Security Admission:** namespace `gyazo` enforces `restricted`, pinned to `v1.36` (the cluster's minor version); `audit` and `warn` use `latest`. Pods run as uid 10001, non-root, all capabilities dropped, read-only root filesystem, `RuntimeDefault` seccomp, `automountServiceAccountToken: false`.
  - **NetworkPolicy:** default-deny ingress and egress in the namespace. Allows: ingress to api:8000 from `envoy-gateway-system` only; egress DNS to kube-dns; egress TCP 443 to `0.0.0.0/0` for api and worker (Storage, Entra token endpoint).
  - **Owner API key:** Key Vault secret `owner-api-key` mounted as a **file** by the Secrets Store CSI add-on using the api workload identity. No `secretObjects`, so it is never synced to a Kubernetes Secret and never placed in an env var. The worker identity has no Key Vault access.
  - **Images:** pinned by digest through kustomize `images:` (hand-pinned from build.yml run 45877215546; CI does not maintain them yet).
  - **Guardrail change:** the owner allowlisted exactly `deploy/manifests/secretproviderclass.yaml` in `.claude/hooks/block_secrets.py`. The file names a secret and must never hold a value; gitleaks in CI is the backstop.
- **Why:**
  - Pinning `enforce` to a version stops a cluster upgrade from silently tightening the policy and rejecting pods mid-deploy; `warn`/`audit` at `latest` surface what the next version would reject first.
  - Default-deny makes every allowed path explicit and reviewable. 443-anywhere is needed because Storage and Entra endpoints have no stable IP set; FQDN filtering needs a Cilium FQDN policy (Advanced Container Networking) or an egress firewall, both paid.
  - A file mount keeps the secret out of `kubectl describe`, env dumps and etcd; rotation is picked up by the add-on (`secret_rotation_enabled`).
  - Digests make the deployed bytes exactly the scanned bytes (D-026); a tag can be moved.
- **Alternatives:**
  - PSA `enforce: latest`: simpler, but an upgrade can break deploys.
  - Env var from a synced Kubernetes Secret: common, but the value lands in etcd and process environments.
  - Egress via Azure Firewall / Cilium FQDN rules: tighter, costs money; revisit if a later threat model needs it.
  - Hook exception via a different filename (e.g. `spc-owner-key.yaml`): avoids touching the guardrail, but hides the file's purpose; the owner chose the explicit allowlist.
- **Trade-offs / residual risk:**
  - Pods can reach any host on 443 (data exfiltration path if the app is compromised). Plain HTTP, IMDS and other ports are blocked.
  - The Cilium claim that a `0.0.0.0/0` CIDR rule excludes in-cluster endpoints is design-verified only; a negative test is a known gap.
  - Digest pins are manual until CI/ArgoCD maintains them (M6).
- **Verified (first apply, 2026-11-27, owner-approved):** `kubectl apply -k --dry-run=server` accepted all 11 resources (after the namespace existed), which covers PSA `restricted` admission. Rollout succeeded with 0 restarts, and `/readyz` returned 200, so the CSI mount, the workload-identity token and storage access all worked. `scripts/smoke.py` passed 15/15 through a port-forward. ~~**Still untested:** the Cilium CIDR negative test (known gap).~~ **Verified 2026-11-27** (negative test, see `docs/spec.md` M2 known gaps): in-cluster targets on 443 are dropped, blob storage connects.

## D-028 Edge: Envoy Gateway v1.10.0 + cert-manager v1.21.3, upload limits at the gateway (M3) — Accepted (researched 2026-11-27)
- **Context:** D-008 chose Gateway API with Envoy Gateway and cert-manager, and D-011 chose a public-IP DNS label with Let's Encrypt HTTP-01. M3 now has to make them concrete: versions, where each piece runs, and the exact policy YAML. Two M2 gaps belong here: the spec's rate limit on `/upload`, and a request-size limit that doesn't trust `Content-Length`. One M3 gap too: api ingress admitted every pod in `envoy-gateway-system`.
- **Decision** (`deploy/edge`, install order and commands in its README):
  - **Versions:**
    - Envoy Gateway chart v1.10.0.
    - CRDs from `gateway-crds-helm` v1.10.0 (Gateway API v1.6.1, **standard** channel, plus the Envoy Gateway CRDs). They are rendered with `helm template` and applied server-side, so no Helm release owns them; the controller chart runs with `crds.enabled=false`.
    - cert-manager v1.21.3, with its CRDs from its chart (`keep`) and `config.gatewayAPI.enabled=true` through the chart's `ControllerConfiguration`.
    - The AKS managed Gateway API is **not** enabled (CRD ownership, D-008).
  - **Namespaces:** Pod Security enforce versions are pinned to v1.36 (D-027).
    - `envoy-gateway-system` (controller and proxy pods): enforce baseline, warn/audit restricted.
    - `cert-manager`: enforce restricted.
    - `edge` (Gateway, TLS Secret, ACME solver): enforce restricted.
  - **Proxy:**
    - EnvoyProxy `public-proxy`, referenced from GatewayClass `eg`: 1 replica, requests 100m/256Mi, memory limit 512Mi. EG then sets Envoy's overload-manager heap limit to 80% of that.
    - LoadBalancer Service bound **by name** to `pip-gyazo-dev` in `rg-gyazo-dev` (D-011, D-021).
    - `externalTrafficPolicy: Local`, the EG default, stated explicitly. It preserves the client source IP, which the per-IP rate limit depends on.
  - **Gateway `edge/public`:**
    - Listener `http:80`: routes from `edge` only. It carries the 308 redirect to HTTPS (method-preserving; for browsers only, since API clients must use https so the key never crosses plain http) and cert-manager's solver route. The solver's Exact path match outranks the redirect's PathPrefix `/`.
    - Listener `https:443`: routes from `gyazo` only. TLS terminates with Secret `gyazo-tls`, and the annotation `cert-manager.io/cluster-issuer: letsencrypt-staging` starts on staging (switched to `letsencrypt-prod` on 2026-11-28 after staging issued; see the status update below).
    - Both listeners are pinned to the hostname. No ReferenceGrant is needed: routes reference same-namespace Services, and the cross-namespace parentRef is allowed by `allowedRoutes`.
  - **ClusterIssuers:** staging and prod, HTTP-01 through `gatewayHTTPRoute` (parentRef `public`, sectionName `http`).
    - Solver Service is `ClusterIP`; the cert-manager default is NodePort.
    - No `email`: it is optional in v1.21, and Let's Encrypt no longer sends expiry mail. The owner may add one; no personal address in the repo.
  - **Upload limits** (BackendTrafficPolicy on a dedicated HTTPRoute `gyazo/api-upload`, exact path `/upload`, all methods):
    - `requestBuffer` `limit: 10304Ki` (10 MiB + 64 KiB = 10,551,296 bytes, the API's own `body_limit`), `mode: BufferAndLimit`.
    - Local rate limit: `sourceCIDR` `Distinct` `0.0.0.0/0`, 10 requests/minute per IP. EG v1.10 keeps up to 10,000 per-IP buckets (LRU).
  - **Client limits** (ClientTrafficPolicy on the Gateway):
    - `maxRequestHeaderLimit: 32Ki`.
    - `requestHeadersReceivedTimeout: 10s` (slow headers).
    - `requestReceivedTimeout: 60s` (a 10 MiB upload needs about 1.4 Mbit/s).
    - No trusted `X-Forwarded-For` hops, so a client can't choose its own rate-limit key.
  - **Network policy:** api ingress now needs namespace `envoy-gateway-system` **and** the proxy pod labels (`app.kubernetes.io/{name=envoy,component=proxy,managed-by=envoy-gateway}`, `gateway.envoyproxy.io/owning-gateway-{name=public,namespace=edge}`). These are the labels in the proxy Deployment's selector in v1.10.0, so they are stable.
  - **App:** uvicorn gets `--forwarded-allow-ips 10.244.0.0/16` (the pod CIDR, D-021), so the client IP and scheme come from Envoy's headers. In 0.54.0, CIDRs are supported and the rightmost untrusted `X-Forwarded-For` entry wins. Under compose the peer is a Docker bridge address, so the headers are ignored locally, which is harmless.
  - **Smaller choices:**
    - Envoy Gateway topology-injector webhook disabled: the node pool has no zones, and it is one less webhook in the way of the nightly stop.
    - cert-manager leader election moved from `kube-system` to `cert-manager`.
    - Controllers get explicit small requests (EG 50m/256Mi; cert-manager components 10m/32-64Mi) with memory limits and no CPU limits.
- **Alternatives:**
  - **AKS application routing add-on with Gateway API** (GA, managed, Istio-based): the fallback. Per the researcher (2026-11-27), it can't configure request body size limits or rate limiting, which are the two things this slice exists for, and it runs heavier always-on pods (D-008).
  - **Istio add-on + EnvoyFilter:** limits are possible, but through raw Envoy config patches that are unsupported, fragile across upgrades and heavier to run.
  - **Envoy Gateway v1.9.4:** the fallback if v1.10.0 shows a regression. Same API for everything used here.
  - **Limits only in the app** (as in M2): the app can't refuse a body it is already receiving, and it can't rate-limit across restarts or replicas cheaply.
  - **A route-wide upload ceiling** as a selector-less rule: dropped. EG sets `AlwaysConsumeDefaultTokenBucket=false`, so that bucket only counts requests that match no other rule, and with the per-IP rule in place it would never count.
- **Why:** Gateway API is the current standard, and Envoy Gateway is its reference-style implementation. Both limits are first-class CRD fields here, not patches. Running cert-manager in-cluster keeps TLS free and automatic with no domain purchase (D-011).
- **Risks:**
  - **Let's Encrypt limits:** `cloudapp.azure.com` is **not** on the Public Suffix List, so certificates count against `azure.com`: 50 per week, shared with every Azure customer. Mitigation: staging first, production requested once, then the Secret is kept (README "Staging to production"). Fallback: own domain + Azure DNS zone (D-011).
  - **PIP binding by name** depends on the PIP-scoped Network Contributor grant plus the RG-scoped public IP reader role (D-029, added 2026-11-27 after the code-path check). Untested until the first Gateway Service.
  - **Pod Security of the generated pods:** EG proxy and ACME solver pods are generated by controllers, so we don't write their specs.
    - Proxy: restricted-compatible per the v1.10.0 source, and admitted locally with no restricted warnings. Not seen on AKS yet, so `envoy-gateway-system` stays enforce baseline until the AKS install shows no warnings.
    - Solver: restricted-compatible per the cert-manager v1.21.3 source. Not run anywhere yet.
  - **`BufferAndLimit` buffers whole uploads in Envoy memory.** The per-IP limit bounds each client, not the total; many addresses at once could push Envoy into overload shedding (heap limit at 80% of 512Mi). Accepted for a demo.
  - **Client IP / rate-limit key:** this relies on Azure LB + `externalTrafficPolicy: Local` preserving the source IP. Needs a live test (the api log shows a public IP; 11 quick requests get a 429).
  - **Nightly stop:** cert-manager's webhook (`failurePolicy: Fail`, cert-manager resources only) vs `az aks stop` (D-025) is untested.
  - **Chart images:** pinned by tag through the chart version, not by digest.
  - **One proxy replica:** a proxy restart is a short public outage.
- **Evidence (2026-11-27):**
  - **Verified (local k3s v1.34 in Docker, throwaway, no cloud):**
    - The README install steps 0-4 ran as written. cert-manager pods were admitted under enforced `restricted`.
    - `kubectl apply -k deploy/edge --dry-run=server` and the apply passed CRD schema, CEL and cert-manager webhook validation.
    - Envoy Gateway reported GatewayClass Accepted, both listeners Programmed/ResolvedRefs, all three routes Accepted, and both policies Accepted.
    - The proxy pod carried exactly the NetworkPolicy labels, and its Service had `externalTrafficPolicy: Local` and both Azure annotations.
    - Through the proxy (in-cluster client, self-signed cert, stub backend):
      - 10,551,296 bytes → 200; one byte more → 413, also with chunked encoding and with PUT; other paths are not limited.
      - 12 requests to `/upload` → 10×200 then 429 with `retry-after`.
      - HTTP → 301 to `https://<host>/...` (tested with 301; changed to 308 after review, schema-validated, not re-run end to end).
      - Envoy appended the real peer to a client-supplied `X-Forwarded-For`.
      - A non-proxy pod in `envoy-gateway-system` was refused by the api NetworkPolicy.
    - The cert-manager controller was scaled to 0 for the test, so no ACME traffic was sent.
  - **Verified (live AKS, read-only):** no Gateway API or cert-manager CRDs exist yet. `kubectl apply -k deploy/manifests --dry-run=server` accepted the tightened NetworkPolicy (the only diff is the added podSelector). The three namespaces pass a server dry run.
  - **Verified (local Docker):** the api image builds; uvicorn 0.54.0 in it trusts 10.244.x.x and not 172.17.0.1 or the node subnet, and it parses the CMD.
  - **Untested:** everything on AKS (PIP binding, the real ACME issuance, Cilium enforcing the label selector, source-IP preservation through the Azure LB, Pod Security on AKS, stop/start). The new api image needs a CI build and a digest repin in `deploy/manifests/kustomization.yaml` before `--forwarded-allow-ips` is live.
- **Status update (2026-11-28, live AKS, orchestrator-run after owner approval):**
  - **Verified:** README install steps 0–4 as written; chart digests matched the pins; controller pods Running. GatewayClass Accepted; Gateway Programmed with 172.169.202.160 (= `pip-gyazo-dev`), LB Service EnsuredLoadBalancer with no `AuthorizationFailed` (PIP binding, D-029). Staging certificate issued through HTTP-01 (issuer "(STAGING) Ersatz Emmer YR2"). From outside the cluster: HTTP → 308 to https; `/healthz` → 200; 12 uploads → 10×401 then 2×429; chunked 10,551,297 bytes → 413; the api log shows the caller's public IP, never 10.244.x.x (source IP preserved through the Azure LB with ETP Local; `--forwarded-allow-ips` live). The Envoy proxy reaches the api through the tightened NetworkPolicy.
  - **Verified:** a server dry run of `enforce=restricted` on `envoy-gateway-system` gives no warnings, so the namespace can be tightened (proposed, not yet changed).
  - **Changed:** the Gateway annotation now names `letsencrypt-prod` (step 2 of "Staging to production"); production issuance is **untested** until it is applied.
  - **Still untested:** the negative NetworkPolicy case on AKS (a non-proxy pod refused), the ACME solver pod's Pod Security on AKS beyond being admitted, stop/start, image digest pinning.
  - **New finding:** the proxy pod didn't fit on one node next to the managed Prometheus add-on (CPU requests 98%); the autoscaler added a second system node. Cost decision tracked in the M3 known gaps.
- **Addendum (2026-12-16): limits for the owner's routes — Accepted (owner, 2026-12-17 UTC, "Yes to both"; orchestrator-reported); live since 14:08 UTC.**
  - **Context:** D-048 adds `GET /api/images` (list) and `DELETE /api/images/<id>` behind the owner key. At the edge they would fall through to route `api`, which has no limit, so key guessing would be unthrottled, and the key can now list and delete everything (security review of `feat/history-delete`).
  - **Decision:** HTTPRoute and BackendTrafficPolicy `gyazo/api-owner`: 60 requests per minute per client IP and a 4 KiB body cap. Three matches: exact `/api/images`; `DELETE` under `/api/images`; and any other request with an `X-API-Key` header. The public `GET /api/images/<id>` and the existing routes keep their behaviour.
  - **Why the header match:** the app also accepts `/api/images%0A` and `/upload%0A` (the `$` in Starlette's route patterns matches before a trailing newline), and Envoy doesn't treat those as the exact paths. So the key could already be guessed without a limit through `/upload%0A`. The header match closes both, and covers later routes that use the same header.
  - **Why 60:** deleting takes two clicks and a wait, and a history page holds 20 images, so one person stays below one request per second. Each match counts separately, so with `/upload` a guesser gets at most 190 tries per minute per IP, hopeless against a random 32-byte key.
  - **Alternatives:**
    - Only the two path matches: leaves the `%0A` paths open.
    - Only the header match: simpler, with one bucket, but then nothing on these paths is limited without the header, and the limit rests on one match.
    - A limit on the catch-all route: would also throttle page loads and the image page's polling.
    - 10 per minute, as for `/upload`: too low for deleting a page of images.
    - Rejecting a trailing newline in the app: worth doing too, but it is an app change and doesn't limit anything.
  - **Risks:** per IP only, so many addresses multiply the tries. People behind one NAT address share the buckets. An upload sent to `/upload%0A` now gets 413 above 4 KiB; no known client does that.
  - **Evidence:** **Verified:** the server dry run accepts everything, and `kubectl diff -k deploy/edge` shows only the two new `api-owner` objects. On live AKS, keyless GETs to `/uploa%64`, `//upload` and `/x/%2e%2e/upload` hit the `/upload` limit, `%2F` gets a redirect, and `/healthz%0A` is accepted as `/healthz`; on the `feat/history-delete` code, `/api/images%0A` with the key lists images. **Design-verified** (v1.10.0 and Envoy v1.40.2 source): match order, one bucket per match, and header matching on all values joined.
  - **Applied 2026-12-17 14:08 UTC** (owner-approved, "Yes to both"). **Verified live:** every variant in `deploy/edge/README.md` gets the expected limit. A 100 kB upload with a fake key still gets 401, so uploads keep their own route. A fast burst gets 429, while `/` and the public image API still answer. The README's original 65 sequential requests showed no 429, most likely because they ran across the once-a-minute refill; it now sends a parallel burst.

## D-029 Control-plane identity: custom public-IP reader at RG scope — Accepted (owner decision 2026-11-27)
- **Context:** D-021 granted the AKS control-plane UAMI Network Contributor on the gateway public IP only, assuming that binding the IP by name (`service.beta.kubernetes.io/azure-pip-name`) is a direct GET. Reading the cloud-provider-azure source (release-1.36) shows otherwise:
  - `reconcilePublicIPs` (`pkg/provider/azure_loadbalancer.go`) calls `listPIP` on the PIP resource group (`azure-load-balancer-resource-group`, here `rg-gyazo-dev`) unconditionally.
  - `getPublicIPAddress` (`pkg/provider/azure_publicip_repo.go`) reads from a per-resource-group list cache, so even the by-name lookup is a LIST.
  - A LIST at RG scope needs `Microsoft.Network/publicIPAddresses/read` at RG scope; a grant on the IP itself doesn't cover it, so the gateway Service would stay `<pending>` with a 403.
  - Sources: the two source files above (raw.githubusercontent.com/kubernetes-sigs/cloud-provider-azure/release-1.36/...), learn.microsoft.com/azure/aks/static-ip, cloud-provider-azure.sigs.k8s.io/topics/azure-permissions/.
- **Decision:**
  - `infra/bootstrap` defines custom role **`gyazo AKS public IP reader (<env>)`**, defined and assignable only at `rg-gyazo-<env>`, with exactly one action: `Microsoft.Network/publicIPAddresses/read`. Its GUID is added to the ci-apply ABAC allowlist (same pattern as the built-in roles).
  - `modules/aks` assigns it to the control-plane UAMI at `rg-gyazo-<env>` scope (`control_plane_pip_reader`, looked up by role name at apply time). The PIP-scoped Network Contributor stays; the write/join side is unchanged.
  - **Review rule relaxation:** D-021's "never RG scope" is relaxed **for this one read-only custom role only**, by owner decision. Review rule: assign it only to the AKS control-plane UAMI, only at RG scope. Network Contributor stays PIP/subnet-scoped.
- **Alternatives:**
  - Built-in **Reader** at RG: reads every resource in the RG (storage, Key Vault, registry configuration), far more than one action.
  - **Network Contributor** at RG: could modify the VNet, subnets and NSGs.
  - **Move the PIP into the node RG** (`MC_*`), where AKS grants itself rights: the IP and its DNS label are lost on every cluster rebuild (D-011).
  - Let AKS create the IP: same loss of the stable hostname.
- **Why:** the narrowest grant that matches the actual code path: one read action, one RG, one identity, no write.
- **Risks / limits:**
  - The UAMI can read every public IP in `rg-gyazo-<env>` (today only `pip-gyazo-<env>`; the AKS outbound IP lives in the node RG). Read-only, so it can't modify or delete any of them. The cloud provider only deletes PIPs it created and tagged as its own; Terraform's `pip-gyazo-<env>` isn't one, and Network Contributor still covers only that IP.
  - **ABAC can't pin the assignee:** the condition allowlists roles, not (role, principal) pairs, and the control-plane UAMI is created by the main config, so its principal ID isn't known to bootstrap and changes on rebuild. ci-apply could therefore assign this read-only role to any non-CI service principal in the RG. Enforced by review instead (rule above). Impact is limited to reading public IP metadata.
  - **Apply order:** bootstrap apply (owner, local) → merge → CI apply of the main env (owner approves the `apply` gate) → edge installs (`deploy/edge`). If the main env is applied first, only the new assignment fails (`role definition not found`); nothing else changes.
  - A brand-new custom role can briefly fail its first assignment with `RoleDefinitionDoesNotExist` (propagation); re-run the apply.
- **Status:** **design-verified** (source read, `terraform plan` of both roots on 2026-11-27: bootstrap 1 add + 1 in-place condition update, main env 1 add). **Applied:** bootstrap 2026-11-27 (owner, local: 1 added, 1 changed); main-env assignment by CI apply run 46086388889 (2026-11-28, owner approved the gate). LoadBalancer binding still **untested**. Becomes **verified** when the first gateway LoadBalancer Service gets `pip-gyazo-dev` as its address with no 403 in the Service events. **Verified (2026-11-28):** the gateway Service got 172.169.202.160 (= `pip-gyazo-dev`); events EnsuringLoadBalancer → EnsuredLoadBalancer, no `AuthorizationFailed`.

## D-030 In-cluster post-deploy smoke test as a Kubernetes Job — Accepted (owner decision 2026-11-28)
- **Context:** `scripts/smoke.py` is the only end-to-end check of a deploy. Against AKS it has run by hand through a port-forward with `OWNER_API_KEY` in the caller's shell, so whoever runs it (the owner or an agent) has to hold the production owner key. The owner decided that the post-deploy smoke test runs inside the cluster, so in the normal workflow the key never leaves Azure and no human or agent handles it. This is a workflow property, not a hard boundary: anyone with cluster-admin (or pod-create rights in `gyazo`) can still mount the key by running a pod as service account `smoke` or `api`.
- **Decision:**
  - **Identity:** a fourth workload identity `id-gyazo-smoke-<env>` in `modules/identity`, federated to `system:serviceaccount:gyazo:smoke`, with exactly one role: **Key Vault Secrets User** on the env vault (the same scope as the api's grant; already on the ci-apply ABAC allowlist, so no bootstrap change). No storage roles: the test goes through the public API like any client, and reads blobs only through the SAS URLs the API hands out. Output `smoke_identity_client_id`.
  - **Key delivery:** the Secrets Store CSI driver mounts Key Vault `owner-api-key` as a file, as the smoke identity (SecretProviderClass `smoke-owner-api-key` in `deploy/manifests/smoke/secretproviderclass.yaml`, file mount only, no `secretObjects`). `smoke.py` reads `OWNER_API_KEY_FILE` (stripped) and falls back to `OWNER_API_KEY`; the file wins if both are set, as in the api's config. Local use is unchanged.
  - **No workload-identity webhook label on the pod:** the CSI driver gets the service account token from the kubelet (CSIDriver `tokenRequests`), so the webhook-injected token isn't needed; leaving it out keeps a usable federated credential out of the test process. **First-run fallback:** if the CSI mount fails with an auth error (token or federated-credential error from the Azure provider in `kubectl describe pod`, not "SecretProviderClass not found"), add `azure.workload.identity/use: "true"` to the pod template and record here that it was needed. Trade-off: a compromised smoke process could then act as `id-gyazo-smoke-<env>` (read vault secrets) for the life of the pod. The service account's client-id annotation is likewise optional for the CSI path (the SecretProviderClass `clientID` carries it) and is kept for that case.
  - **Image `gyazo-smoke`** (`app/smoke/Dockerfile`): same base digest, uv pin, `apt-get upgrade`, pip removal and uid 10001 as the api/worker images; `httpx` and `pillow` from a standalone `app/smoke/pyproject.toml` + `uv.lock` (not a root workspace member, so the image carries two packages, not the api/worker set; httpx locked at 0.28.1, the version CI's e2e runs `smoke.py` with). Entrypoint `python smoke.py`; the base URL is the argument.
  - **CI:** `smoke` is a third entry in `build.yml`'s image matrix (build + Trivy on PRs, push to ACR on `main`) and in Dependabot's docker directories. The matrix produces the check name **`image build + scan (smoke)`**. It becomes a required check on `main` after its first run, like the other two (D-026, retro rule): it is the only gate on the image that runs with the owner key. The workflow has no path filter, so the check always reports. The owner or orchestrator adds it to the ruleset.
  - **Manifests** (`deploy/manifests/smoke`, its own kustomization, not included in `deploy/manifests`, so routine applies don't create it): service account `smoke`; a **suspended CronJob used as a Job template** (`kubectl create job --from=cronjob/smoke` per run; `backoffLimit: 0`, `activeDeadlineSeconds: 300`, `ttlSecondsAfterFinished: 3600`, PSA restricted, read-only root); NetworkPolicy with no ingress and egress to DNS, the Envoy proxy pods on 10443, and TCP 443 outside the cluster.
  - **Target:** the public URL `https://gyazo-dev-px0x8.centralus.cloudapp.azure.com` (both the argument and `PUBLIC_BASE_URL`).
- **Alternatives:**
  - **Orchestrator reads the Key Vault secret locally and runs `smoke.py`** (port-forward or public URL): rejected. An agent would handle a production secret, which is what this decision removes.
  - **A separate smoke-only API key:** rejected. A second credential to create, store and rotate, and the API would need a second accepted key; the upload path still needs storage behind it, so it doesn't reduce what the test touches.
  - **A CI job via GitHub OIDC:** it would need a network path to the cluster or a way to get the key into the runner (both widen access). Deferred: in M6 an ArgoCD PostSync hook reuses this Job template, which gives post-deploy smoke in the delivery pipeline without the key leaving the cluster.
  - **A plain Job manifest instead of a suspended CronJob:** a Job is immutable and single-use, so every run would need a delete and re-apply, and applying the manifests would start a run as a side effect. The CronJob gives a uniquely named Job per run from one reviewed spec. Risk: someone un-suspends it; the schedule is once a year, and a run is harmless.
  - **Port-forward target from inside the cluster** (`http://api.gyazo`): would skip DNS, TLS and Envoy, the parts most likely to break on an edge change.
- **What it does and doesn't exercise (design-verified, not yet observed):** from inside the cluster, the public IP is not reached through the Azure load balancer. The cluster runs Cilium with kube-proxy replacement (`kube-proxy-replacement: true`, socket LB host-namespace only; `kube-system/cilium-config` read on 2026-11-28), which treats a LoadBalancer Service's external IP as a Service frontend and translates it to an Envoy pod, as kube-proxy does. cloud-provider-azure doesn't set `ipMode: Proxy`. Whether Cilium applies `externalTrafficPolicy: Local` to in-cluster traffic to the LB IP (node-local backends only) is not settled; with one node it makes no difference, with more nodes a smoke pod on a node without an Envoy pod could get no backend (smoke README troubleshooting). Because policy is evaluated after translation, the smoke NetworkPolicy allows the proxy pods on container port 10443 (Envoy Gateway v1.10.0 maps listener ports below 1024 to port + 10000, `internal/gatewayapi/listener.go`). **So the test does not exercise the Azure LB rule, the NSG, the ETP Local health probes or source-IP preservation**; the external `curl` checks in `deploy/edge/README.md` still cover those. It does exercise DNS, the certificate, Envoy routes and filters, the api, the owner key from Key Vault, the worker, and Blob storage with the user-delegation SAS over the internet.
  - Evidence that settles the path (first run): the api log shows the smoke pod's 10.244.x.x address as the client (short-circuited) or the AKS outbound public IP (hairpin through the Azure LB). Record which here.
- **Residual risks:**
  - **Key Vault Secrets User is vault-wide.** It lets the smoke identity (and the api identity) read every secret in `kv-gyazo-<env>`. Today the vault holds only `owner-api-key`, so that's the same reach. A second secret in the vault would widen smoke's reach without any change here; if one is added, move to per-secret RBAC (role assignment scoped to the secret) or a separate vault. Tracked in the M3 known gaps.
  - **Exfiltration path:** the pod has the key in a file and egress to TCP 443 anywhere (needed for Blob SAS URLs, which have no stable IP list), so a compromised smoke image could send the key out. Mitigations: the image is pinned by digest (the scanned bytes are the bytes that run), its Python dependencies come from a hashed `uv.lock` (`--frozen`), the base image is digest-pinned, and every build is Trivy-scanned. Not mitigated: a malicious release of a locked package before it was locked.
  - **Second lock file:** `app/smoke/uv.lock` can drift from the root lock CI's e2e tests `smoke.py` with, and no Dependabot ecosystem updates either lock (known gap).
- **Open items:**
  - **SecretProviderClass location (owner decision, resolved):** the owner allowlisted `deploy/manifests/smoke/secretproviderclass.yaml` by exact path in the `block_secrets` hook, next to the api's entry; renaming the file to slip past the hook was rejected (D-027 already rejected that pattern). The file is in the smoke kustomization.
  - ~~The smoke identity's client ID goes into the service account and SecretProviderClass after the apply (all-zero placeholder until then).~~ Done: CI apply run 46189147028 created `id-gyazo-smoke-dev` (3 added); client ID `d8b07c69-354e-4bb1-ba5e-a6d8fafd2176` pinned in both files.
  - ~~The `gyazo-smoke` digest goes into `kustomization.yaml` after the first `main` build (all-zero placeholder until then).~~ Done: build run 46189147068 (main e499ddd) pushed `sha256:f2d093c887310fc0cb2ee1a380c63f38cf594b8b002c90825773aaef2bc76f97` (the tagged image index, same convention as api/worker); pinned in `deploy/manifests/smoke/kustomization.yaml`.
  - ~~Needs the production Let's Encrypt certificate: `smoke.py` verifies TLS.~~ Done 2026-11-28 (production certificate issued; see the status update below).
- **Status:** **design-verified**. Local evidence (2026-11-28): `terraform plan` of envs/dev = 3 to add (identity, federated credential, role assignment), 0 change, 0 destroy; the image builds and Trivy (v0.76.2, CI flags) exits 0; in the image under a read-only root with all capabilities dropped, uid is 10001, pip is absent, and the key is read from a mounted file; kustomize, kubeconform (k8s 1.36, strict) and checkov pass; `scripts/tests/test_smoke_key.py` covers key loading (file wins over env, newline stripped, missing file raises) and runs in CI's `uv run pytest`. **Verified (2026-11-28):** the apply (CI run 46189147028, 3 added) and the first `gyazo-smoke` push (build run 46189147068); both placeholders filled. **Untested:** the CSI mount as the smoke identity, the Job on AKS, the network path described above.
  - **Status update (2026-11-28, first run on AKS, `smoke-20261128194033`):** manifests applied (server dry run, then apply). **Verified:** the pod started and `load_key()` read the CSI-mounted `owner-api-key` as `id-gyazo-smoke-dev` without the `azure.workload.identity/use` label, so the first-run fallback was **not** needed; the pod reached Envoy through the smoke NetworkPolicy (reached Envoy and received its staging certificate; verification failed as expected). It then failed with `httpx.ConnectError: CERTIFICATE_VERIFY_FAILED` because the staging CA isn't trusted (expected). **Not settled:** short-circuit vs hairpin (no request reached the api, so there is no api log line to read); with two nodes now (M3 capacity gap), the ETP Local question for in-cluster clients is live too. **Untested:** the full 15-check run, which waits for the production certificate.
  - **Status update (2026-11-28, full run): verified.** Orchestrator-run after owner approvals. Job `smoke-20261128195641`: **15/15 PASS** in the cluster against the public HTTPS URL, with the owner key mounted from Key Vault via the CSI driver as `id-gyazo-smoke-dev`. A second run after the D-033 trim, `smoke-20261128200935`, also passed 15/15. **Still untested:** short-circuit vs hairpin. Nobody checked which path the in-cluster request took (the api log's client address for the smoke requests wasn't recorded), so it remains unknown; the ETP Local question for in-cluster clients on a multi-node pool is open too.

## D-031 Metrics: managed Prometheus + Azure Monitor dashboards with Grafana; `prometheus-client` in the apps (M3) — Accepted (owner decision 2026-11-28)
- **Context:** M3 needs RED metrics (rate, errors, duration) and one Grafana dashboard for the api and worker. The cluster is one 8 GiB node, and the budget is $50/month. D-009 chose self-hosted kube-prometheus-stack. Researched 2026-11-28 against the Azure retail prices API and Microsoft Learn:
  - Azure Managed Grafana Essential can no longer be created.
  - Standard X1 costs about $61/month for its nodes plus $6 per active user, so it is over budget on its own.
  - "Azure Monitor dashboards with Grafana" is free and can read managed Prometheus.
- **Decision (metrics only; supersedes D-009 for metrics, while logs and traces stay open for M4):**
  - **Backend:** the AKS metrics add-on (`monitor_metrics`) sends to an Azure Monitor workspace, with the collection wiring in Terraform. The dashboard is an Azure Monitor dashboard with Grafana, kept as code in `observability/`. Scraping uses a PodMonitor (`azmonitoring.coreos.com/v1`) in `gyazo`, and a NetworkPolicy admits only the scraper to the metrics port.
  - **Instrumentation:** the apps use `prometheus-client` 0.26.0 directly, not prometheus-fastapi-instrumentator, which pins a starlette major version and had a release gap. OpenTelemetry is deferred to M4: its FastAPI instrumentation is still beta and the OTLP path into the workspace is unverified.
  - **Port:** metrics are served on a **separate port 9100** (`METRICS_PORT`; unset or 0 means off), never on the public app port. So no gateway route can expose `/metrics`.
  - **Labels:**
    - The route label is the route template. When routing never ran (upload_guard's early 4xx), the template is matched directly. Unknown paths get `static` (the web mount) or `unmatched`.
    - Non-standard methods become `other`, and status is grouped into classes.
    - `/healthz` and `/readyz` are excluded.
    - The worker's `result` is one of `ok`, `error`, `invalid`, `poison`, `malformed`.
  - **Queue depth:** `worker_queue_depth` is polled at most every 15 s on the worker loop. It reads NaN when the read fails, so a backlog is never hidden behind a stale value.
  - **Images:** both set `PROMETHEUS_DISABLE_CREATED_SERIES=True`, which removes the `*_created` series and roughly halves the counter series that are ingested and billed.
- **Alternatives:**
  - (A) Managed Prometheus + Azure Managed Grafana Standard: about $67/month fixed, over budget.
  - (B) kube-prometheus-stack: no extra cost, but about 1 GiB of RAM on one node, a privileged PSA namespace for node-exporter, and data lost at each nightly stop without a disk.
  - (AWS: Amazon Managed Service for Prometheus + Amazon Managed Grafana, which is billed per user with no instance fee.)
- **Why:** CLAUDE.md prefers managed options. This is the cheapest managed Grafana path, at an estimated $3–10/month for ingestion ($0.16 per 10M samples) and negligible queries. The workspace is serverless, so the nightly stop only leaves scrape gaps.
- **Trade-offs:**
  - There is no Grafana alerting; Prometheus rule groups in the workspace replace it.
  - Grafana is portal-only, with each user signing in as themselves.
  - The dashboard resource uses a preview API (`2025-09-01-preview`).
  - Viewers need Monitoring Data Reader on the workspace. That is an IAM change, and it goes on the ci-apply allowlist if it is codified.
  - It runs as a single process; several uvicorn workers would need prometheus-client multiprocess mode.
- **Status:**
  - Instrumentation is **verified locally**: 118 tests (123 after the review follow-ups), and a compose run scraped both :9100 endpoints with no IDs in labels.
  - The backend, scraping on AKS and the measured cost are **untested**.
  - **Verified 2026-11-28 (`az role definition list`):** the worker's "Storage Queue Data Message Processor" role lacks `queueServices/queues/read`, so it can't call Get Queue Metadata and `worker_queue_depth` reads NaN on AKS. Fix: give the worker "Storage Queue Data Reader" on the `image-jobs` queue in a separate infra PR (branch `infra/managed-prometheus`; IAM, owner approves). Tracked as an M3 known gap in `docs/spec.md`. (Closed 2026-11-28: applied and verified, see the D-032 amendment.)
  - A client disconnect before the response starts (`asyncio.CancelledError`) is recorded as status 499 (`4xx`) and re-raised, so it doesn't inflate the 5xx ratio. Alternative considered: skip recording, which would hide aborted requests and their duration entirely.

## D-032 Managed Prometheus infra: explicit DCE/DCR, no recording rules, dashboard via azapi preview, IAM and apply order (M3) — Accepted (implements D-031; applied in runs 46194847561 and 46197956096)
- **Context:** D-031 (owner decision 2026-11-28, merged in #28) chose the AKS managed Prometheus add-on plus a free Azure Monitor dashboard with Grafana. This entry records how it is built. Researched 2026-11-28 (design-verified) from three sources: Microsoft's add-on Terraform sample (github.com/Azure/prometheus-collector, `AddonTerraformTemplate/main.tf`), the `Microsoft.Dashboard` REST spec `2025-09-01-preview`, and the azurerm v5.14.0 provider docs and source. The AWS equivalent of the whole setup is Amazon Managed Service for Prometheus with the EKS managed scraper, plus a Grafana dashboard. The DCR/DCE pair plays the role of the scraper's remote-write destination config.
- **Decision:**
  - **Resources** (new `infra/terraform/modules/monitoring`, wired from `envs/dev`):
    - `azurerm_monitor_workspace` `amw-gyazo-<env>`: the Prometheus metrics store (AMP also calls it a "workspace").
    - `azurerm_monitor_data_collection_endpoint` and `azurerm_monitor_data_collection_rule`, both kind Linux. Both are named `MSProm-<location>-<cluster>`, truncated to 44 and 64 characters as in the sample. The DCR says "the add-on's Prometheus stream goes to this workspace"; the DCE is the ingestion URL.
    - `azurerm_monitor_data_collection_rule_association` from the cluster to the DCR. Deleting it silently stops collection.
    - `monitor_metrics {}` on the cluster (`modules/aks`) turns the add-on on (`ama-metrics` pods in `kube-system`). `annotations_allowed` and `labels_allowed` are left null, so there are no extra kube-state-metrics label series. The read-only plan shows an **in-place update** (`+ monitor_metrics {}`, no replacement).
  - **Explicit DCE/DCR, not the workspace defaults:** the workspace creates a default DCE/DCR in its managed resource group, and `az aks update --enable-azure-monitor-metrics` would wire up that pair.
    - Gain: writing ours out keeps every piece in Terraform state and in `rg-gyazo-<env>`, where it is reviewable, tagged and destroyed with the env.
    - Cost: an extra, unused default pair sits in the managed RG.
  - **No recording-rule groups** (`azurerm_monitor_alert_prometheus_rule_group`):
    - The az CLI onboarding creates Microsoft's default node and Kubernetes recording rules, and so does the sample. We skip them.
    - The dashboard queries the raw app metrics instead (`rate()` and `histogram_quantile()` at query time), which is cheap at this traffic.
    - Trade-off: there are no precomputed series for the Kubernetes default dashboards, and every panel recomputes from raw buckets.
    - Alert rule groups (and the `Microsoft.AlertsManagement` provider they need) come with the SLO work in M4.
  - **Dashboard as code:**
    - Source: `observability/dashboards/gyazo-red.json`, a Grafana model (schemaVersion 39) with a `datasource` variable of type prometheus. Every query uses `$__rate_interval`.
    - API row: request rate by route, 5xx ratio, and p50/p95/p99 latency by route.
    - Worker row: jobs/s by result, error+poison ratio, p95 duration, and queue depth.
    - Deployed with `azapi_resource` `Microsoft.Dashboard/dashboards@2025-09-01-preview` (`gyazo-red-<env>`) and its child `dashboardDefinitions` named `default`.
    - The child's `serializedData` is the file contents as a string; the REST spec types it as a string of "escaped dashboard JSON".
    - azapi 2.14's embedded schema knows both preview types: the plan ran with `schema_validation_enabled = true`.
    - **Untested:** whether the service wants the bare Grafana model (as sent) or a wrapper object, and whether the dashboard resource is offered in `centralus`.
  - **IAM** (each needs owner approval at apply):
    1. **Worker identity: Storage Queue Data Reader on the `image-jobs` queue** (`modules/identity`, `worker_roles.queue_reader`, queue scope).
       - Why: `worker_queue_depth` calls Get Queue Metadata, which needs `queueServices/queues/read`. Message Processor lacks it (verified via `az role definition list`, D-031).
       - No new message access: Reader's only data action, `messages/read` (peek), is already in Message Processor.
    2. **ci-apply ABAC allowlist: add Storage Queue Data Reader** (`infra/bootstrap/roles.tf`, `delegable_role_names`).
       - The allowlist is written once, as role names. Their GUIDs are looked up and fed into both the write set (`@Request`) and the delete set (`@Resource`) of the condition, so one entry covers both.
       - Review rule: assign it only to the worker identity, at queue scope only.
    3. **Owner: Monitoring Data Reader on `rg-gyazo-<env>`** (`infra/bootstrap/roles.tf`, `human_monitoring_data_reader`, next to the AKS RBAC Cluster Admin grant).
       - Why: Grafana queries the workspace as the signed-in user, which needs the data action `Microsoft.Monitor/accounts/data/metrics/read`. Subscription Owner has no data actions.
       - RG scope: the workspace doesn't exist at bootstrap time, and the grant then survives a rebuild. It covers only workspaces in this RG.
       - In bootstrap because ci-apply can only grant to service principals.
    - **No role assignment for the add-on:** it authenticates to the DCR with the cluster's own monitoring identity, which AKS sets up. Design-verified from the sample, which has none; untested here.
  - **Resource providers are an owner step:**
    - `Microsoft.Monitor`, `Microsoft.Dashboard` and `Microsoft.Insights` are NotRegistered in the subscription (checked 2026-11-28).
    - azurerm 5.x defaults `resource_provider_registrations` to `none` (v5.14.0 docs: "In version 5.0 and later, the default value ... is `none`"). So Terraform won't try to register them, and ci-apply couldn't anyway with RG-scoped rights.
    - The owner runs this once, before the main apply:
    ```sh
    az provider register --namespace Microsoft.Monitor
    az provider register --namespace Microsoft.Dashboard
    az provider register --namespace Microsoft.Insights
    az provider show -n Microsoft.Monitor --query registrationState   # repeat until Registered
    ```
    - `Microsoft.AlertsManagement` is not needed (no rule groups). **Superseded 2026-12-09:** M4's rule groups need it, and the Log Analytics workspace needs `Microsoft.OperationalInsights`. The owner approved registering both after apply run 48447817804 failed on them (`docs/evidence/2026-12-09-m4-observability/`).
  - **Managed resource group:**
    - The workspace creates `MA_amw-gyazo-<env>_<location>_managed` outside `rg-gyazo-<env>`. Its name can't be changed after creation, and it is deleted with the workspace.
    - Untested: whether ci-apply (Contributor on `rg-gyazo-<env>` only) can create a workspace that makes an RG elsewhere. The Monitor resource provider creates that RG, not the caller, so it is expected to work.
  - **Kubernetes:**
    - A named port `metrics` (9100) on the api and worker containers.
    - NetworkPolicy `metrics-scrape` admits only `kube-system` pods labelled `rsName: ama-metrics` (the add-on's ReplicaSet, which scrapes PodMonitors), on 9100 only.
    - PodMonitors `api` and `worker` (`azmonitoring.coreos.com/v1`, 30 s interval, label limits 63/511/1023) live in their own kustomization, `deploy/manifests/monitoring`. The CRD exists only once the add-on runs, and `kubectl apply -k deploy/manifests` must keep working without it.
    - kubeconform validates the PodMonitors against the datreeio CRD catalog, which has `azmonitoring.coreos.com/podmonitor_v1`.
  - **Apply order:**
    1. Owner registers the providers.
    2. Owner applies `infra/bootstrap` locally (allowlist + owner role), with the plan shown first.
    3. Merge, then CI apply of `envs/dev` (owner approves the `apply` gate): add-on, workspace, DCE/DCR/DCRA, dashboard, worker role.
    4. `kubectl apply -k deploy/manifests` (ports, NetworkPolicy, and the api and worker images built from main e88945a (#28, build run 46191048494), pinned by digest in this PR, so that 9100 actually serves).
    5. `kubectl apply -k deploy/manifests/monitoring`.
    - If step 3 runs before step 2, only the worker's new assignment fails (ABAC 403). If it runs before step 1, the monitor and dashboard resources fail with `MissingSubscriptionRegistration`.
- **Alternatives:**
  - `az aks update --enable-azure-monitor-metrics`: one command, but the wiring lives outside Terraform and drifts from state.
  - The workspace's default DCE/DCR via AKS: fewer resources, but they sit in the managed RG and aren't in state.
  - Microsoft's default recording rules: more resources and more ingestion, for dashboards we don't use yet.
  - A dashboard built in the portal: not reviewable or reproducible.
  - Having ci-apply grant the owner's Monitoring Data Reader: impossible by design (the ABAC condition allows only service principals).
- **Why:** everything that sends, stores or shows metrics is in reviewed code. Each IAM addition is one data-plane read role for one need, at the narrowest scope that survives rebuilds.
- **Cost:**
  - Ingestion is the only meter (D-031: about $0.16 per 10M samples).
  - The add-on's default targets (kubelet, cAdvisor, kube-state-metrics, node-exporter) run with the minimal ingestion profile. They are expected to produce more samples than the two apps.
  - The estimate stays at D-031's $3–10/month; the measured figure is recorded at M3 close.
- **Status:** **design-verified**.
  - Local evidence (2026-11-28): fmt, validate (both roots), tflint, checkov and kubeconform pass. Read-only `terraform plan` of `envs/dev`: 7 to add, 1 to change (AKS in place), 0 to destroy.
  - **Untested (at proposal time):** provider registration, the apply, managed-RG creation as ci-apply, add-on auth without a role assignment, the dashboard definition format and region, scraping through the NetworkPolicy on AKS, and the measured cost. Current state of each: amendment below and `docs/spec.md` M3 known gaps.
- **Amendment 2026-11-28 (after the apply):**
  - **Applied.** CI apply run 46194847561 failed partway: AKS returned `400 OperationNotAllowed` ("Operations are not allowed when the managed cluster is not in the Running power state") because the nightly `aks-power` stop had stopped the cluster. Before that it had created the workspace (and, as ci-apply, the managed RG `MA_amw-gyazo-dev_centralus_managed`), the dashboard and its definition, and the worker's `queue_reader` assignment. The owner started the cluster (aks-power run 46197489968) and approved a manual `apply.yml` dispatch, run 46197956096: "Apply complete! Resources: 3 added, 2 changed: AKS `monitor_metrics` in place, plus the dashboard definition re-sent after the service had rewritten its `serializedData`, 0 destroyed" (AKS `monitor_metrics` in place, DCE, DCR, DCRA). **Verified** (run logs).
  - **Lesson:** AKS configuration changes require the cluster to be Running; the nightly stop makes a CI apply that touches the cluster fail partway (400 OperationNotAllowed). Start the cluster (aks-power, owner-approved) before merging/applying anything that changes `azurerm_kubernetes_cluster`. Added to `docs/workflow.md` (Approving a CI apply). A pre-apply power-state check in `apply.yml` is proposed for later, not added here (a workflow change needs its own review and a manual dispatch run).
  - **Add-on auth needs no role assignment.** **Verified:** the workspace ingests the add-on's default jobs (`count by (job)(up)` shows node, cadvisor, kubelet, kube-state-metrics, networkobservability-cilium), and `up{namespace="gyazo"}` = 1 for the gyazo/api and gyazo/worker PodMonitor targets (so the `metrics-scrape` NetworkPolicy admits the scraper under Cilium). `worker_queue_depth` reads 0, a number, so the Storage Queue Data Reader assignment works.
  - **Dashboard definition drift.** The service accepted the bare Grafana model as `serializedData`, but rewrites it on every write: it adds `id`, sets `title` to the resource name (`gyazo-red-dev`), sets `uid` to the resource ID with `/` replaced by `~`, and increments `version`. azapi reads the stored body back, so every plan showed an in-place update. Matching the fields in the file can't fix it, because `version` increments on each write.
    - **Decision:** `lifecycle { ignore_changes = [body] }` on `dashboard_definition` plus `replace_triggers_external_values = sha256(var.dashboard_json)`. Editing `observability/dashboards/gyazo-red.json` changes the hash and replaces the definition (DELETE + PUT; the `2025-09-01-preview` REST spec has `DashboardDefinitions_Delete`).
    - **Doc basis** (azapi v2.14.0, `docs/resources/resource.md`): `replace_triggers_external_values` "Will trigger a replace of the resource when the value changes and is not `null`" and "Terraform will destroy and recreate the resource unless either the planned or state value is null". So adding it to the existing resource (state value null) does not replace. The same page says to prefer `lifecycle.ignore_changes` over `ignore_body_changes` when the paths are static.
    - **One-time in-place update:** the read-only plan after this change shows only `+ replace_triggers_external_values = "<hash>"` (1 to change). In azapi v2.14.0 that attribute isn't tagged `skip_on:"update"` (`internal/services/azapi_resource.go`), so the update sends a PUT of the body in state, which is the service's own stored copy. Harmless; afterwards the plan should be clean (**untested** until that apply).
    - **Title:** left as "gyazo RED" in the file. The service forces it to the resource name anyway, and with the body ignored there is nothing to fight; an env-specific title in a shared file would be worse.
    - **Alternatives:** `ignore_changes` alone (clean plan immediately, but edits to the file would never deploy); a `terraform_data` with `triggers_replace` plus `replace_triggered_by` (same effect, one extra resource); `azapi_resource_action` doing the PUT (re-runs on body change as an update rather than a replace, but no read-back and a state move); matching `id`/`title`/`uid` in the file (fails on `version`).
    - **Trade-off:** a dashboard edit is a short delete-then-create of the definition instead of an update. Edits made in the portal are no longer shown as drift; they stay until the next change to the file replaces the definition. The replace path (DELETE then PUT of the fixed-name `default` definition) is **untested** until the first edit of the JSON file.

## D-033 Trim our CPU requests so the cluster fits on one D2s_v6 node again (M3) — Accepted (owner decision 2026-11-28; applied 2026-11-28, PR #32)
- **Context:** the managed Prometheus add-on (D-031, D-032) adds about 430m of CPU requests (`ama-metrics` 2×170m, `ama-metrics-node` 70m, ksm, targets). Afterwards the single `Standard_D2s_v6` system node (about 1900m allocatable) had 1867m requested (98%) before the Envoy proxy pod existed. The proxy (100m plus a 10m shutdown-manager sidecar) went Pending (`Insufficient cpu`) and the cluster autoscaler added a second node (max_count 2). Most of the requests are managed AKS components we can't change (`ama-metrics`, CoreDNS, the workload identity webhook, metrics-server, CSI drivers and others). Running a second node costs about $0.114/h more (D2s_v6 retail, centralus) whenever the cluster is up. A `Standard_D4s_v6` node costs about double. (AWS equivalent: trimming pod requests so an EKS managed node group stays at one instance instead of scaling out.)
- **Decision:** lower the CPU *requests* of the pods we own. Limits and memory don't change.
  - api 100m → 50m, worker 100m → 50m (`deploy/manifests`).
  - Envoy proxy container 100m → 50m (EnvoyProxy `public-proxy`, `deploy/edge/gatewayclass.yaml`).
  - Envoy Gateway controller 50m → 25m (`deploy/edge/values/envoy-gateway.yaml`).
  - smoke Job 50m → 25m.
  - Not changed: cert-manager (3×10m), the ACME HTTP-01 solver (cert-manager default 10m, transient) and the proxy's shutdown-manager sidecar. The sidecar's 10m/32Mi is hardcoded in EG v1.10.0 (`DefaultShutdownManagerContainerResourceRequirements` in `internal/infrastructure/kubernetes/proxy/resource.go`). Overriding it would need an `envoyDeployment.patch`, which isn't worth 10m.
  - The autoscaler keeps max_count 2 as a safety valve.
- **Measured headroom** (measured by the orchestrator with kubectl on 2026-11-28: sum of running pods' container CPU requests; DaemonSet copies on the second node subtracted). State at the time: both nodes running, Envoy proxy running (at the old 100m + 10m), no smoke Job. All running pods together requested 2196m; the DaemonSet pods on node `vmss000003` requested 329m, so the single-node equivalent today is 1867m. The system/managed share is 1867m − (api 100 + worker 100 + EG controller 50 + cert-manager 30 + proxy 110) = 1477m. One node has about 1900m allocatable.

  | | Before | After |
  |---|---|---|
  | System/managed pods | 1477m | 1477m |
  | api + worker | 200m | 100m |
  | EG controller | 50m | 25m |
  | cert-manager (3 pods) | 30m | 30m |
  | Envoy proxy + shutdown-manager | 110m | 60m |
  | **Steady state** | **1867m (33m headroom)** | **1692m (208m headroom)** |
  | + smoke Job (transient) | +50m | +25m |
  | + ACME solver (transient, renewals only) | +10m | +10m |
  | **Worst case** | **1927m (over by 27m)** | **1727m (173m headroom)** |

  The earlier 1867m reading on node 1 (taken before the proxy existed) doesn't reconcile exactly with this one; pod placement and transient pods changed in between. Re-check with `kubectl describe node` after the apply.

  **Correction (verified after the apply, 2026-11-28):** the table counts container CPU requests only. After the trim those sums matched the prediction exactly: 2196m across both nodes before, and node 02 1507m + node 03 514m − 329m DaemonSet copies = **1692m** single-node after. But the scheduler counts more than containers: `kubectl describe node` ("Allocated resources", which includes init containers and pod overhead) showed node 02 at **1607m** and node 03 at **614m**, about 100m more per node than the container sums. So the scheduler-effective single-node figure is about **1790m of 1900m, about 110m headroom**, not 208m. Worst case with the transient smoke Job (25m) and ACME solver (10m) is about 1825m (about 75m headroom). It still fits, with less margin than planned. **Method note:** next time, measure with `kubectl describe node` → "Allocated resources" (what the scheduler sees), not by summing container requests.
- **Rollout:** applying restarts the single-replica api, worker and Envoy proxy (a brief public blip, seconds) and the EG controller (reconciliation only; traffic keeps flowing through the running proxy). The rolling update's surge pods need CPU headroom, so apply while the second node still exists.
- **Scale-down:** `modules/aks` sets no `auto_scaler_profile`, so the cluster autoscaler runs with AKS defaults. Per AKS defaults (not re-verified): `skip-nodes-with-local-storage=true`, `skip-nodes-with-system-pods=true`, `scale-down-delay-after-add` 10m, utilization threshold 0.5. So the autoscaler may *not* remove node 2 if it hosts a pod with an `emptyDir` volume (api, worker and the Envoy proxy all use `emptyDir`) or a kube-system pod without a PodDisruptionBudget. After the apply, check `kubectl -n kube-system get cm cluster-autoscaler-status -o yaml` and the node events. If node 2 stays, the options (each needs owner approval, none implemented here) are: cordon and drain node 2 (a cluster change) and let the autoscaler remove it; or a later infra change (`cluster-autoscaler.kubernetes.io/safe-to-evict: "true"` annotations on our pods, or `auto_scaler_profile` with `skip_nodes_with_local_storage = false`).
- **Alternatives:**
  - Keep 2 nodes while the cluster runs: no change and more headroom, but +$0.114/h.
  - One `Standard_D4s_v6` node: room for M-AI and replicas, at about twice the node cost.
  - Trim only api and worker: steady 1767m (133m headroom), worst case 1827m. It would fit by the measured figures, but the margin depends on a single reading that doesn't fully reconcile with the earlier one, so the proxy, controller and smoke Job are trimmed too.
- **Trade-offs:**
  - A CPU request is a scheduling reservation and the weight for CPU shares under contention. With smaller requests our pods get a smaller share when the node is busy (for example, the worker thumbnailing while `ama-metrics` scrapes).
  - Limits are unchanged, so idle CPU can still be used in bursts. The Envoy proxy and the EG controller have no CPU limit.
  - 173m of worst-case headroom (by the measured figures) is enough for today but not for growth. A new managed add-on, a second replica of api or proxy, or an AKS version that raises system requests can put us back on two nodes. That is safe (the autoscaler adds a node), but it costs money.
  - The M-AI processor will need real CPU and memory: revisit the node size before it lands.
- **Status:** applied and verified (see the status updates below). The close condition was: the changes applied, the system pool back to 1 node (by autoscaler scale-down, or an owner-approved drain, see Scale-down), and every pod scheduled (no Pending) with the smoke Job passing. The 1477m system figure was superseded by the `kubectl describe node` reading (correction above).
  - **Status update (2026-11-28, orchestrator-run after owner approvals): applied, verified.** PR #32 applied: api, worker and the Envoy proxy restarted at 50m; the EG controller at 25m (helm revision 2, chart digest `dcb82a14…`); the smoke CronJob at 25m. No Pending pods; strict-TLS `/healthz` returned 200; smoke `smoke-20261128200935` passed 15/15. Headroom is about 110m in the scheduler's view, not 208m (see the correction above).
  - **Scale-down (blocker confirmed live, resolved by an owner-approved drain; verified):** the autoscaler reported `scaleDown: NoCandidates` while node `aks-system-10791802-vmss000003` was at 32% requested and hosted only api, worker, the Envoy proxy and DaemonSet pods. That matches the prediction above: the AKS default `skip-nodes-with-local-storage` blocks nodes whose pods use `emptyDir`. The owner approved a cordon and drain (`kubectl drain aks-system-10791802-vmss000003 --ignore-daemonsets --delete-emptydir-data`). All pods rescheduled onto node 02, none Pending, and public `/healthz` returned 200 during and after the drain. The lasting fix is D-034 (`safe-to-evict` annotations), so the next scale-down doesn't need a manual drain.
  - Node removal: **verified** 2026-11-29 01:22 UTC: the autoscaler marked aks-system-10791802-vmss000003 toBeDeleted and the pool went to count 1; `kubectl get nodes` shows only vmss000002, no Pending pods, `kubectl describe node` CPU requests 1792m (94%), and smoke-20261128202223 passed 15/15 (smoke Job names carry the local time, EST, UTC−5; the removal time is UTC).

## D-034 Mark our pods `safe-to-evict` so the cluster autoscaler can remove a node (M3) — Accepted (orchestrator, follows from D-033; applied and verified 2026-11-29, drain-free scale-down still untested)
- **Context:** on 2026-11-28 the AKS cluster autoscaler reported `scaleDown: NoCandidates` for node `aks-system-10791802-vmss000003` at 32% requested, which hosted only api, worker, the Envoy proxy and DaemonSet pods. `modules/aks` sets no `auto_scaler_profile`, so AKS defaults apply, including `skip-nodes-with-local-storage=true`: the autoscaler won't evict a pod with an `emptyDir` (or `hostPath`) volume unless the pod carries `cluster-autoscaler.kubernetes.io/safe-to-evict: "true"`. All three of our pods mount an `emptyDir`, so the node stayed until the owner drained it by hand (D-033). (AWS equivalent: the same annotation works for Cluster Autoscaler on EKS; Karpenter uses `karpenter.sh/do-not-disrupt` instead.)
- **Decision:** add the pod-template annotation `cluster-autoscaler.kubernetes.io/safe-to-evict: "true"` to:
  - the api Deployment (`deploy/manifests/api.yaml`). Its `/tmp` emptyDir holds only multipart uploads that Starlette spools for requests in flight. Eviction fails those requests, as any pod restart does; stored images live in Blob storage.
  - the worker Deployment (`deploy/manifests/worker.yaml`). Its `/tmp` exists only so libraries that ask for a temp directory don't fail on the read-only root; images are processed in memory, and an interrupted job comes back after the queue visibility timeout.
  - the Envoy proxy pods, through EnvoyProxy `public-proxy` `spec.provider.kubernetes.envoyDeployment.pod.annotations` (`deploy/edge/gatewayclass.yaml`). In Envoy Gateway v1.10.0, `KubernetesDeploymentSpec.Pod` is a `KubernetesPodSpec` whose `Annotations` "are the annotations that should be appended to the pods" (`api/v1alpha1/shared_types.go`). The controller merges them into the Deployment's pod template (`internal/infrastructure/kubernetes/proxy/resource_provider.go`, `getPodAnnotations`). The proxy's only emptyDir is the shutdown-manager's `/tmp`, which holds the `/tmp/shutdown-ready` marker (`proxy/resource.go`); its other volumes are Secret, ConfigMap and projected.
  - None of the three emptyDirs holds data that must survive the pod, so none was left out.
- **Alternatives:**
  - **`auto_scaler_profile { skip_nodes_with_local_storage = false }`** in `modules/aks`: cluster-wide, so it would also cover pods we don't own that might keep real data in an emptyDir. It's also a Terraform change to the AKS cluster (CI apply, cluster must be Running). Rejected: the per-pod annotation is narrower and sits next to the volume it vouches for.
  - **`cluster-autoscaler.kubernetes.io/safe-to-evict-local-volumes: "tmp"`** (names the volumes that may be lost): more precise, but every one of our emptyDirs is scratch, and the plain annotation is the form AKS documents. Can switch later if a pod gains a volume that must not be lost.
  - **Manual cordon and drain each time:** works (done once in D-033), but it is a cluster change that needs owner approval every time the pool scales out and back.
- **Trade-offs and risks:**
  - The autoscaler can now evict our single-replica pods to remove a node: a short outage of that pod (seconds, the same as a rollout). There is no PodDisruptionBudget, because with one replica a `minAvailable: 1` PDB would block every eviction. Add PDBs when replicas go to 2 (api.yaml header).
  - The annotation doesn't affect scheduling or the nightly stop/start; it only changes what the autoscaler considers movable.
  - Other blockers stay: `skip-nodes-with-system-pods` still keeps a node with a kube-system pod that has no PDB (not the case on 2026-11-28).
- **Rollout:** a pod-template change, so applying `deploy/manifests` restarts api and worker, and applying `deploy/edge` makes Envoy Gateway roll the proxy Deployment (a brief public blip). Each needs the owner-approved `kubectl apply -k`. With about 110m CPU unrequested on the single node (scheduler view, D-033), apply `deploy/manifests` and `deploy/edge` one at a time and confirm no Pending pods (`kubectl get pods -A --field-selector=status.phase=Pending`) between them: three surge pods at once would need about 160m (api 50m, worker 50m, proxy 50m + 10m shutdown-manager), and a Pending surge pod either stalls the rollout or makes the autoscaler add a node, which costs money. After applying `deploy/edge`, check the proxy: `kubectl -n envoy-gateway-system get deploy -l gateway.envoyproxy.io/owning-gateway-name=public -o jsonpath='{..template.metadata.annotations}'` must show `cluster-autoscaler.kubernetes.io/safe-to-evict: "true"`. Until then the `envoyDeployment.pod.annotations` field is design-verified from source only.
- **Status:** **design-verified** (EG v1.10.0 source read; kustomize render, kubeconform and checkov pass). **Untested** until applied. Verified when, after the next scale-out, the autoscaler removes the underused node without a manual drain.
- **Status update (2026-11-29):** applied (owner-approved, `deploy/manifests` then `deploy/edge`, no Pending pods between them); the annotation is **verified** live on the api and worker pods and in the Envoy proxy Deployment's pod template. A scale-down without a manual drain is still **untested** (M3 known gaps).

## D-035 Failure experiment method: in-cluster open-loop load Job, client CSV as primary evidence (experiment 1, M3) — Accepted (run 2026-11-29, verified)
- **Context:** success criterion 4 needs five written-up failure experiments; experiment 1 (kill pod) belongs to M3. A pod restart on this system lasts seconds (single replica of api and worker, D-033; readiness period 10 s), while managed Prometheus scrapes every 30 s and the dashboard rates over at least 2 min (D-031, D-032). The api's RED metrics also can't see requests that stop at Envoy while no api pod is ready. Uploads need the owner key, which by D-030 should never leave Azure, and the gateway limits `/upload` to 10/min per client IP (D-028). Plan: `experiments/01-kill-pod/plan.md`. (AWS equivalent of the whole thing: an AWS FIS `aws:eks:pod-delete` experiment with a load test running in the cluster and CloudWatch as secondary evidence.)
- **Decision:**
  - **Fault:** plain `kubectl delete pod` (and, for the worker variant, `kubectl scale` to 0 and back to stage a backlog). No chaos tooling.
  - **Load generator:** new `scripts/load.py` (async httpx; Pillow for the test PNGs). **Open loop**: requests go out on a fixed schedule whether or not earlier ones finished, so an outage produces failed rows instead of fewer rows (closed loops under-report outages, "coordinated omission"). One CSV row per request on stdout (UTC timestamp, kind, status or exception class, latency); `# ` summary lines with failure windows (first failure to next success) and a **data check** (every 201 upload reaches `ready` and its `/i/<id>` returns 302; exit code 1 if not). Never prints the key (header only; errors by class name) or image IDs (capability URLs; rows carry a sequence number). A client-side rolling cap of 8 uploads per 60 s (configurable to at most 9) sits under the gateway's 10/min; config that would exceed it is refused before the key is read, and an upload over the cap at runtime is skipped and recorded, never sent.
  - **Placement: in the cluster**, as a Job against the public URL, like the smoke test. Two suspended CronJob templates in `deploy/manifests/experiments` (own kustomization, not applied by routine applies): `load-steady` (variant 1a: 480 s of 2 GET/s + 1 upload/10 s) and `load-burst` (variant 1b: seed + 7 large uploads, then 300 s of GETs). Two templates because `kubectl create job --from` can't override args.
  - **Identity: reuse service account `smoke`** and SecretProviderClass `smoke-owner-api-key` (D-030; Key Vault Secrets User only). No new identity, federated credential or role assignment, so no IAM change.
  - **Image: reuse `gyazo-smoke`**, which now also copies `scripts/load.py` (`app/smoke/Dockerfile`); the Job sets `command: ["python", "load.py"]`. Same two dependencies (httpx, pillow), same base, scan and digest pinning. The experiments kustomization first pinned an all-zero placeholder digest so it couldn't run by mistake; since `build.yml` run 46212944836 (main b5698f3) both it and `deploy/manifests/smoke` pin that image index (`sha256:7612eb03…`).
  - **NetworkPolicy `load`:** egress to DNS, the Envoy proxy pods on 10443, and TCP 443 to `pip-gyazo-dev`/32 only. Narrower than smoke's 443-to-anywhere, because `load.py` never follows the 302 to Blob storage.
  - **Evidence ranking:** (1) the client CSV for duration and data loss; (2) managed Prometheus for side effects (worker results, queue depth, new process series, scrape health), with the exact PromQL in the plan; (3) Kubernetes event and condition timestamps for the recovery timeline. Optional keyless cross-check from outside (`--target index`, GET `/`) through the Azure LB, which the in-cluster Job skips.
- **Alternatives:**
  - **Run `load.py` on the owner's or orchestrator's machine with the key:** rejected; an agent or human would hold the production key, which D-030 removed.
  - **Keyless GETs from outside only:** no key involved and it exercises the Azure LB, but without uploads there is no data-loss check and nothing for the worker. Kept as the optional cross-check.
  - **k6, vegeta or Locust:** good open-loop tools, but each is a new image or binary to pin, scan and give the key to, for a load of 2 req/s. Revisit if experiment 3 (saturate queue) needs real throughput.
  - **Azure Chaos Studio (AKS faults via Chaos Mesh) or Chaos Mesh directly:** installs controllers and CRDs on a node with about 110m of CPU headroom (D-033) and adds an Azure resource and IAM for Chaos Studio. Overkill for one pod delete; reconsider for experiments that need network faults.
  - **A dedicated load identity:** a fourth federated credential and Key Vault grant (Terraform + IAM) for the same secret with the same reach. No security gain over reusing `smoke`.
  - **Prometheus as primary evidence:** 30 s scrapes and ≥ 2 min rate windows can't size a 15 s outage, and the api metrics don't count Envoy's 503s.
  - **A separate `gyazo-load` image:** cleaner naming, but another Dockerfile, lock file, matrix entry and required check for an identical dependency set.
- **Trade-offs and risks:**
  - The in-cluster path probably skips the Azure LB (Cilium short-circuits the public IP to the Envoy pod; design-verified, while D-030 lists short-circuit vs hairpin as untested); if so, the outage measured is Envoy + api.
  - The load pod shares the node: 25m CPU request; with a replacement api pod surging while the old one terminates, in the scheduler's view (D-033 correction: about 1790m requested of 1900m, about 110m free) the worst case is about 1790m + 25m + 50m = 1865m, about 35m margin. It fits, but thin: the pre-flight reads `kubectl describe node` "Allocated resources" and requires at least 75m free, and a Pending pod aborts the run (untested).
  - The smoke image now carries a second script with the owner key in reach; its egress policy is the narrower one above, and the image is still digest-pinned and Trivy-scanned. Changes under `app/` need the orchestrator's `/security-review`.
  - Clocks: node, API server and laptop clocks are compared at about 1 s accuracy.
  - The test uploads (about 150 small and 8 large synthetic PNGs) stay in storage until a retention policy exists (M4 gap); deleting them would be a data deletion.
- **Status:** **verified** on AKS 2026-11-29 (run below); before the run, design-verified. `load.py` is unit-tested offline with `httpx.MockTransport` (rate cap, config refusal, failure windows, data check, no key or ID in output). The manifests render with `kubectl kustomize` (offline only); nothing is applied. The image with `load.py` is built and pinned (verified: build run 46212944836, ACR index tagged b5698f3). Before the run, untested on AKS: pulling and running that image, the Job, and every number in the hypotheses.
  - **Run 2026-11-29 (verified, orchestrator-run after owner approvals; `experiments/01-kill-pod/results.md`):** the smoke image with `load.py` pulled and passed (`smoke-20261128210511` 15/15); the templates installed; three 1a runs and three 1b runs (`load-steady-*`, `load-burst-*` Jobs) produced the CSVs in `experiments/01-kill-pod/data/` with no key and no image ID in them. The method worked as designed: the open-loop CSV sized a 2.5 s outage that the 30 s scrapes could not see, and the api's metrics showed no 5xx while the client saw 503s (H1a.6). Capacity held at 108m free before every run, with no Pending pod. One method deviation: the hard-kill 1b variant used `--grace-period=0 --force` instead of `--grace-period=1` (owner's choice), and it still delivered SIGTERM. Method lessons for experiments 2–3 (results section 7): wait for the 8th upload row before scaling the worker up, script the PromQL capture per run, and make `load.py` poll status during the run.
- **Process note (2026-11-29):** the `deploy/manifests/experiments/` manifests were written by a general-purpose agent together with `scripts/load.py`, not by `infra-writer` as CLAUDE.md asks for manifest edits. That is a deviation; it was mitigated by two fresh reviewer passes and the security review, and future manifest edits go back to `infra-writer`.

## D-036 A `tutor` agent and milestone explainers in `docs/learning/` (process, after M3) — Accepted (owner decision 2026-12-05)
- **Context:** the owner is learning cloud infrastructure by building this project and wants to explain every part of it in interviews. The orchestrator explains as it works, but those explanations are brief and mid-task, and gaps showed up (e.g. reading the RED dashboard at M3 sign-off).
- **Decision:** add `.claude/agents/tutor.md`, an agent whose only job is the owner's understanding: on request it explains a concept, PR, decision or dashboard (why first, AWS equivalents, anchored in this repo's files and evidence, check-yourself questions, interview angle). At each milestone close it writes `docs/learning/mN.md`. It may write only under `docs/learning/`; it never edits code, infra, settings or other docs, never touches cloud resources and never reads secrets. The orchestrator keeps explaining as it works; the tutor fills gaps.
- **Alternatives:** (1) orchestrator explains everything inline: no extra agent, but explanations stay shallow and compete with build work; (2) a skill instead of an agent: runs in the main context, cheaper, but adds long explanations to the build session's context and has no separate written output; (3) external course material: not anchored in this project.
- **Why:** a separate agent gives deeper, repo-specific explanations without bloating the build session, and the explainers become a study guide and interview material. Cost: one subagent run per request or milestone.
- **Trade-offs:** each run starts cold (re-reads the repo) and doesn't see chat history unless the orchestrator passes it. The agent has the Write tool (Edit dropped after review; a full rewrite of its own file is enough), so the "only `docs/learning/`" limit is an instruction, not enforced. A path-guard hook was considered and not added: hooks are registered in the owner's `.claude/settings.json`, and the tutor's output always goes through a PR, where CLAUDE.md tells reviewers to reject changes outside `docs/learning/`. Revisit if the tutor ever writes outside a PR.
- **Status:** agent added and M3 explainer written in the same PR (reviewed); untested as a named agent type until the next session loads it (the M3 explainer was produced by a general-purpose agent following `tutor.md`).

## D-037 Resize the system pool to Standard_D4s_v6 (M4) — Accepted (owner decision 2026-12-05)
- **Context:** the single `Standard_D2s_v6` system node (2 vCPU, 8 GiB) has about 110m CPU unreserved in the scheduler's view (D-033 correction). M4 wants the managed KEDA add-on. Its CPU and memory requests are not documented and not tunable (learn.microsoft.com/azure/aks/keda-about); the upstream KEDA chart defaults to 100m per component, about 300m for its 3 components (**unverified** for the add-on). M4 tracing and the M-AI processor (D-022) also need room. None of these fits in 110m. (AWS equivalent: changing the instance type of an EKS managed node group, e.g. m6i.large → m6i.xlarge.)
- **Decision:** `module "aks"` in `envs/dev/main.tf` passes `node_vm_size = "Standard_D4s_v6"` (4 vCPU, 16 GiB). The module default stays `Standard_D2s_v6`. Nothing else changes: `node_max_count` stays 2, and `temporary_name_for_rotation` and `max_surge` are unchanged.
- **How it applies** (**design-verified** from the azurerm docs): with `temporary_name_for_rotation` set, `vm_size` is not ForceNew, so the expected plan is `~ update in-place` on `azurerm_kubernetes_cluster`. The provider rotates the pool through the temporary pool `systemtmp` (per the docs: create the temporary pool, delete and recreate the system pool at the new size, delete the temporary pool; exact step order unconfirmed, see known gaps) and does **not** cordon or drain. With one node, expect a few minutes of full outage (**estimate**). Apply with the cluster Running (M3 rule) and the pool at 1 node, in a quiet window; confirm the plan shows an in-place update and not a replacement of the cluster. Pre-apply check: `az aks nodepool show -g rg-gyazo-dev --cluster-name aks-gyazo-dev -n system --query count` returns 1 (at 2 nodes the rotation could need 12 vCPU and fail midway). Note: `apply.yml`'s destroy guard does not fire, because the rotation happens inside the provider and the plan only shows `update`; the approver sees "1 to change" while the node is actually replaced. Recovery: if the apply fails midway, re-run it and check `az aks nodepool list` for a leftover `systemtmp` pool (it costs money until removed).
- **Quota** (**verified** 2026-12-05): `az vm list-skus -l centralus --size Standard_D4s_v6` shows no restrictions; the Dsv6 family quota is 10 vCPU with 2 in use (`az vm list-usage`). Dsv6 is Gen2 only, has no ephemeral OS disk (the pool already uses Managed) and uses NVMe (**design-verified**, Microsoft Learn Dsv6 page). During rotation the peak is about 8 vCPU (the temporary D4 pool plus the recreated D4 pool, if the steps run as above), which fits in 10. In steady state the pool can reach 2 D4 nodes (8 vCPU); a surge upgrade at 2 nodes would need 12 > 10 and fail (known gap below).
- **Cost** (**verified**, Azure retail prices API, 2026-12-05, Linux pay-as-you-go, centralus): D2s_v6 $0.114/h, D4s_v6 $0.228/h, so +$0.114/h per node (about +$2.74/day if on 24 h; the nightly stop, D-025, limits the hours). At about 8 h/day the D4s_v6 node alone is about $55/month against about $27 for the D2s_v6. The D-017 budget is $50/month, so a full month of daily use would exceed it. The project ends soon (M4, M-AI, demo, teardown in about 2–3 weeks), so the expected extra spend is roughly $10–16 in total (**estimate**: ~8 h/day for ~17 working days × $0.114/h); with 2 nodes up the worst case is $0.456/h; raising the budget is optional (owner, portal).
- **Alternatives:**
  - **`az aks nodepool update --node-vm-size` in place** (a real surge and drain, so a shorter outage; needs Azure CLI ≥ 2.93): rejected. It is an out-of-band change and Terraform must stay the source of truth; a few minutes' outage on dev is acceptable.
  - **Self-install a small KEDA via Helm on the D2s_v6:** rejected by the owner. We would own its upgrades, it breaks "prefer managed add-ons" (CLAUDE.md), and it only defers the M-AI capacity gap.
  - **Add a second (user) node pool:** more cost and a tight quota (10 vCPU).
- **Why:** one larger node gives room for KEDA, tracing and the M-AI processor with a managed add-on, one Terraform-managed change and no new pool. The cost doubles per node-hour, which the owner accepted.
- **Known gaps:**

  | Gap | Owner | Close by |
  |---|---|---|
  | D-017 budget may alert (50% = $25) on a busy month; raising it is optional given the short timeline | owner | optional |
  | ~~KEDA add-on's real requests: measure with `kubectl describe node` (Allocated resources) after enabling it~~ **Closed 2026-12-06 UTC:** 420m CPU (D-039, `docs/evidence/2026-12-06-keda-addon/`) | orchestrator | closed |
  | ~~Rotation step order not read from the azurerm 5.14.0 source~~ **Closed 2026-12-06 UTC:** observed at apply (two outage windows, see "Applied" below; evidence in `docs/evidence/2026-12-05-node-resize/`) | orchestrator | closed |
  | Dsv6 quota 10 vCPU: a surge upgrade at 2 D4 nodes needs 12. Request 10 → 16 (free, owner) or keep `node_max_count` 2 and accept that upgrades only succeed at 1 node | owner | before M4 close |
- **Applied 2026-12-05/06 (verified):** PR #41 merged as 2013eb7; `apply.yml` run 47578409196: plan job 0 add / 1 change / 0 destroy; apply job approved by the owner at 23:56 UTC, `Modifications complete after 8m54s`, `Apply complete! Resources: 0 added, 1 changed, 0 destroyed`, finished 00:05:25 UTC.
  - **Rotation and outage (verified, `/healthz` probe every ~5 s from apply start; CSV in the same folder):** two outage windows, consistent with (inferred, not observed directly) pods moving to `systemtmp` and then back to the recreated `system` pool: 23:58:18–00:00:05 (~1 min 50 s) and 00:02:59–00:04:09 (~1 min 10 s; first failure was a 503), about 3 minutes in total; a drain was not observed (the provider docs say none is done). Outside those windows every probe returned 200.
  - **Result (verified; command output saved in `docs/evidence/2026-12-05-node-resize/`):** a single pool `system`, `Standard_D4s_v6`, count 1, `Succeeded`; no leftover `systemtmp`. `/healthz` and `/readyz` return 200.
  - **Headroom (verified; managed Prometheus / kube-state-metrics at 00:08 UTC and `kubectl describe node` at 01:07 UTC (2026-12-06), both saved in the same folder; `az aks command invoke` is disabled on the cluster; the Prometheus figures were read before `kubectl` access was confirmed, and `kubectl` then worked because the owner's public IP had changed back to the allowlisted one, with no allowlist change):** node `aks-system-37964184-vmss000000`: allocatable 3.86 CPU / 11.5 GiB; requested 1.692 CPU / 3.62 GiB by kube-state-metrics, 1792m (46%) / 3804Mi (32%) by `kubectl describe node` (which also counts pods kube-state-metrics doesn't) → about **2.07 CPU** and 7.8 GiB unreserved by the CLAUDE.md method (was about 0.11 CPU on the D2s_v6). No Pending or Failed pods.
- **Status (before apply; superseded by "Applied" above):** design-verified (Terraform change only; fmt, validate of both roots and tflint pass; checkov shows no new findings vs main). **Verified:** the plan output (CI run 47577607414; local plan at 8ec81ac: 0 to add, 1 to change, 0 to destroy). Untested until applied: the rotation step order, the outage length and the post-resize headroom.

## D-038 Standing approval for routine cloud changes (process) — Accepted (owner decision 2026-12-05)
- **Context:** CLAUDE.md required the owner's approval for every cloud change, including no-op-risk applies and cluster start/stop. The owner now understands the platform, wants to finish quickly (M4, M-AI, demo, teardown) and offered "full control of everything, including commands that change the infrastructure". The orchestrator recommended a narrower standing approval instead; the owner accepted it ("Yes, do what you suggested").
- **Decision:** Pre-approved, without asking, and nothing else: (1) `terraform apply` (including approving the `apply` environment gate with the owner's `gh` session) when the plan has **0 destroy/replace, no IAM, role-assignment or federated-credential changes, and every changed attribute is additive or neutral for cost and security posture**, with any expected disruption (for example a node rotation) stated in chat before approving; (2) starting/stopping AKS, which is pre-approved despite its running cost; (3) `kubectl apply -k`/`-f` of manifests under `deploy/manifests/` from a clean checkout at `origin/main` (SHA reported) whose PR passed a fresh reviewer, when `kubectl diff` shows nothing on the ask list, in particular no RBAC, ServiceAccount identity, workload-identity or NetworkPolicy loosening, no Secret/SecretProviderClass changes, no new paid resources, no new public routes, no replica/autoscaler-max/resource increases beyond measured headroom and no securityContext/PodSecurity loosening; never `--prune`, `kubectl delete` or `-R` over experiment manifests; Helm and Argo not covered until the owner agrees (owner added this class in chat: "yes, you may pre-approve reviewed merged manifests"); experiment steps that delete or break things stay asked. Class (3) has no mechanical backstop beyond the `kubectl diff` check; the applied SHA and diff summary are reported. If `kubectl diff` can't run, the test fails (ask). Image or registry changes that don't come from the reviewed PR are not covered; no kustomize remote bases or `helmCharts` generators (follow-up after review of PR #42). The orchestrator reads the plan before approving and never approves a plan it hasn't read; for an infra PR the check happens before the merge, because `apply.yml` runs on push to `main`. `apply.yml`'s destroy/replace guard is the mechanical backstop. The run ID and plan summary are reported afterwards. Still asked every time: destroys and replacements (including teardown); IAM and federated credentials; secrets and key rotation; spending money or raising cost (new paid resources, SKU/size changes, node count or autoscaler max, log retention/ingestion, AI/token spend); security-posture changes (network exposure, API server allowlist, run command, firewall/NSG rules, auth or key-access settings, retention, soft-delete or purge protection, Key Vault access); deleting data; changes to environment protection, branch protection, required checks, `apply.yml` or its guard, the state backend or OIDC trust; and any other command that creates, changes or deletes cloud or cluster resources (including `kubectl`/`helm`/`az` mutations) outside the three pre-approved classes.
- **Independence note:** with the orchestrator both merging and approving the gate, the environment gate is no longer an independent control for qualifying plans. The independent controls left are the fresh reviewer, the auditor and the `apply.yml` destroy/replace guard. A gate approved by the orchestrator is recorded under the owner's GitHub identity, so the environment log shows the owner as approver; the run ID is reported in chat each time. Narrowed after review of PR #42 (an open clause for "other no-cost changes" was removed because it would have covered free but security-weakening changes).
- **Unchanged:** reviewer and fresh-reviewer rules, auditor sign-off before merge/apply/milestone, the M3 rule (cluster Running before AKS changes), and the owner's own controls (permission mode, hooks, `settings.json`), which the orchestrator never edits.
- **Alternatives:** (a) full control, as offered: rejected by the orchestrator's recommendation, because a wrong destroy or IAM change can lose data or lock the owner out, and a human gate on destructive and privileged changes is the production-style story for the portfolio; (b) keep per-change approval: slows the remaining milestones for changes that carry little risk.
- **Why:** almost all remaining applies (e.g. the KEDA add-on) and manifest deploys (class 3) are routine and additive; monitoring rules and App Insights are additive too but new billable resources, so they are asked (see Note). The risky classes keep a human in the loop.
- **Note:** some M4 changes are still gated even so: the KEDA federated credential (IAM) and any new paid resource (App Insights, even though its first 5 GB/month of ingestion is free) need the owner's yes.

## D-039 M4 stack: KEDA add-on with its own identity, App Insights traces over Entra, Prometheus burn-rate alerts — Accepted as design (orchestrator, researched 2026-12-06 UTC); IAM and billable batches approved by the owner 2026-12-06 ("Yes, both batches"); the NetworkPolicy was dropped (not needed)
- **Context:** M4 adds queue-driven worker scaling, distributed tracing and SLO alerting (`docs/m4-plan.md`) on the 4-vCPU node (D-037). The spec named Tempo for traces. Facts below were checked against Microsoft Learn, the azurerm 5.14.0 docs and the KEDA 2.19 docs on 2026-12-06 (**design-verified** unless noted). AWS equivalents: KEDA on EKS (or ECS scaling on SQS depth), X-Ray / CloudWatch Application Signals, Amazon Managed Prometheus alert rules → SNS email.
- **Decision — autoscaling:**
  - Managed KEDA add-on, `workload_autoscaler_profile { keda_enabled = true }`. AKS 1.36 ships KEDA 2.19.0-6.
  - A dedicated UAMI `id-gyazo-keda-<env>` with **Storage Queue Data Reader at queue scope only**, federated to `system:serviceaccount:kube-system:keda-operator`. Queue Data Reader is the minimum role: it is the one with `queues/read`, which Get Queue Metadata (approximate count) needs. It is already on the ci-apply ABAC allowlist.
  - The add-on owns the keda-operator ServiceAccount, so the `azure.workload.identity/client-id` annotation plus an operator restart is a **manual, runbook step** outside Terraform (known gap below).
  - In the `gyazo` namespace: a `TriggerAuthentication` (`podIdentity.provider: azure-workload`, `identityId` = KEDA UAMI client ID) and a `ScaledObject` on the worker (azure-queue, `accountName` + `queueName`).
  - Starting values: `queueLength: 5`, `minReplicaCount: 1` (stable SLO, no cold start; scale-to-zero is a later option), `maxReplicaCount: 3` (abuse cap and headroom), `pollingInterval: 30`, `cooldownPeriod: 300`.
  - `spec.replicas` is removed from the worker Deployment, so the KEDA-created HPA owns the count. There is no separate HPA on the worker.
- **Decision — tracing:**
  - App Insights instead of Tempo: no in-cluster backend to run on one node, Entra-only ingestion, and 5 GB/month free.
  - A new Log Analytics workspace (none exists today) and a workspace-based `azurerm_application_insights` with `local_authentication_enabled = false`, a 0.2 GB/day cap on both the workspace (`daily_quota_gb`) and App Insights (`daily_data_cap_in_gb`) as a hard cost backstop (which one binds for workspace-based resources is unverified, so both are set), and 30-day retention on the workspace.
  - Monitoring Metrics Publisher for the api and worker UAMIs on the App Insights resource only. This role is **not** on the ci-apply ABAC allowlist, so a bootstrap PR adds it first (an IAM change, so the owner approves).
  - Python: `azure-monitor-opentelemetry` with `credential=ManagedIdentityCredential(client_id=...)` and sampling via `OTEL_TRACES_SAMPLER`. The newer `microsoft-opentelemetry` distro is revisited once its exporter is GA.
  - The connection string is an identifier once local auth is off. It's still kept out of git and supplied at deploy time.
  - Trace context is propagated manually, because azure-storage-queue only traces its own HTTP calls and a queue message has no headers. The api injects W3C `traceparent`/`tracestate` into the message JSON. The worker extracts it (tolerating a missing or malformed carrier) and uses it as the parent of its process span, with a link to the producer span. This follows the OTel messaging conventions for single-message processing and gives one tree in the App Insights transaction view.
  - **M7 impact:** M7 ("log → trace link in Grafana") assumed Tempo; if M7 is kept it becomes a Log Analytics/App Insights correlation (see the spec M4 re-targeting note). (M7 later dropped, D-042.)
- **Decision — SLO and alerts:**
  - The SLI is edge availability from Envoy proxy metrics. A `azmonitoring.coreos.com/v1` PodMonitor scrapes `:19001/stats/prometheus` with a `metricRelabelings` keep-list (cost control), ~~plus a NetworkPolicy admitting the scraper~~. **Dropped (2026-12-06, verified with `kubectl get networkpolicy -A`):** `envoy-gateway-system` has no NetworkPolicy, so the scraper can already reach :19001. Any Ingress policy that selected the proxy pods would isolate them and block the public listeners unless it allowed them too. That is the edge default-deny change already re-targeted to M9.
  - `azurerm_monitor_alert_prometheus_rule_group` scoped to `amw-gyazo-dev` and the cluster, with multi-window burn-rate rules for a 99.5% SLO and a stuck-job rule.
  - An `azurerm_monitor_action_group` created with no receivers and `ignore_changes` on `email_receiver`; the owner adds their email in the portal (the D-017 precedent), so the address is never in the repo or the workflows. **Correction (found by infra-writer):** `ignore_changes` doesn't keep it out of the **state**: a refresh reads `email_receiver` back into the remote state. Accepted: the state blob sits in a private, Entra-only storage account (D-012), and the address isn't a secret. The D-017 budget email is in the state the same way.
  - The rules live once in `observability/rules/slo.yml`, are unit-tested with `promtool test rules` in a new required CI job, and Terraform reads the same file with `yamldecode`.
  - Prometheus rule groups have no per-rule charge, only query samples.
- **Alternatives:**
  - Reuse the worker UAMI for KEDA: rejected. It holds blob, table and message-delete rights, and the operator is cluster-wide. (Even the dedicated identity is usable by any TriggerAuthentication in any namespace; acceptable on a one-user cluster where only the orchestrator creates them.)
  - Connection-string auth for KEDA: impossible, since shared key is disabled.
  - Tempo in-cluster: rejected for capacity and operations.
  - Span links only: the App Insights view is built on parent/child, so it would likely show disconnected traces (unverified).
  - The `microsoft-opentelemetry` distro now: it depends on a beta exporter.
- **Cost (owner approves as one batch):**
  - Log Analytics + App Insights: free up to 5 GB/month. The 0.2 GB/day cap bounds the worst case to about 6 GB/month, roughly $2.30 if exceeded (the estimate the owner approved; superseded by the confirmed figures below).
  - **Confirmed before apply (researcher, 2026-12-09; verified via the Azure Retail Prices API and Microsoft Learn):**
    - **Price:** Central US Analytics Logs ingestion is $0 for the first 5 GB/month (per billing account, shared across workspaces; this is the only workspace), then $2.76/GB. Workspace-based App Insights is billed through its workspace (design-verified).
    - **Which cap binds:** for workspace-based App Insights the effective cap is the **minimum** of the two settings ("Set daily cap on Log Analytics workspace"). They do not add up: 0.2 GB/day total.
    - **Caps are best effort:** an overshoot is still billed, and collection stops until the daily reset.
    - **Worst case** (cap hit every day): 6 GB/month, about $2.76 with the free tier (close to the $2.30 estimate that was approved) or $16.56 without it; at 1.5× overshoot about $11 with the free tier, $25 without. A realistic demo (20–100 MB/day) is $0.
    - The action group with no receivers is free. Rule groups are charged only for query samples (negligible, not quantified).
    - The owner was told these figures in chat on 2026-12-09, before the apply.
  - Alert rules: query samples only, expected to be negligible.
  - Email: expected free at this volume (**unverified**).
- **Add-on applied (verified, 2026-12-06 UTC):** PR #44, apply run 47593171312, 2m04s, no downtime (probe), gate approved by the orchestrator under D-038 class 1. Accepted risk: the add-on installs Microsoft-managed cluster-wide components in `kube-system` (operator, `external.metrics.k8s.io` APIService, admission webhook, ClusterRoles); no public endpoint and no Azure identity; judged neutral for security posture (reviewer judgement, disclosed to the owner in chat).
- **Known gaps:**

  | Gap | Owner | Close by |
  |---|---|---|
  | keda-operator SA annotation is outside Terraform and may be reverted by add-on upgrades | orchestrator | M4 close: runbook step plus a post-upgrade check |
  | Envoy proxy container port name (`metrics`?) for the PodMonitor | orchestrator | when the PodMonitor is deployed |
  | App Insights rendering of the queue hop (parent vs link) | orchestrator | A2 evidence |
  | ~~App Insights per-GB price in centralus, and which daily cap binds (workspace vs App Insights)~~ **Closed 2026-12-09 (verified):** $2.76/GB after 5 GB/month free; effective cap is min(0.2, 0.2); see Cost | orchestrator | closed |
  | ~~KEDA add-on's real resource requests (D-037 gap)~~ **Closed 2026-12-06 UTC (verified):** 420m CPU / 420Mi (2 replicas each of operator 100m, metrics-apiserver 100m, webhooks 10m); node at 2212m of 3860m requested, about 1.65 CPU free (`docs/evidence/2026-12-06-keda-addon/`) | orchestrator | closed |
- **Owner approval (2026-12-06, in session):** "Yes, both batches".
  - **IAM:** the KEDA UAMI, its federated credential and Storage Queue Data Reader (queue scope); the keda-operator SA annotation and restart; the TriggerAuthentication and ScaledObject; the bootstrap ABAC allowlist adds Monitoring Metrics Publisher; Monitoring Metrics Publisher for the api and worker on App Insights.
  - **Billable:** Log Analytics and App Insights (0.2 GB/day caps each), the Prometheus rule groups and the action group.
  - **Still to ask:** the Envoy PodMonitor (Managed Prometheus ingestion), making `promtool rules test` a required check, and the poison injection and role removal in the experiments.
- **Implementation notes:**
  - The App Insights overlay is `deploy/appinsights/` (kustomize won't load a file outside its own directory or nest an overlay in its base). Once traces are live, deploy with `kubectl apply -k deploy/appinsights`: applying `deploy/manifests` alone removes `envFrom` and silently stops trace export.
  - **Stuck-job threshold:** the dequeue branch is `max(worker_max_dequeue_count) > 3`, not the planned `> 5`. A job is poisoned at dequeue 5 (MAX_ATTEMPTS), so `> 5` only coincided with the poison branch. `> 3` fires at dequeue 4, one attempt before the poison at 5; `> 5` would never fire before the job is given up (found in review; a promtool boundary test covers it). A worker that hangs stops reporting altogether, which this rule doesn't cover.
  - **Applied and deployed (verified, 2026-12-10 UTC):** bootstrap local apply (1 change); apply run 48447817804 failed partway on unregistered providers; apply run 48448982442 succeeded (6 added) after owner-approved registration; KEDA, App Insights and the Envoy PodMonitor are deployed from 1c0fc78. Evidence: `docs/evidence/2026-12-09-m4-observability/`. **Retro item:** check resource-provider registration for every new resource type at planning time (plan/validate can't see it).
  - checkov can't parse a rule block's `for` attribute, so `modules/monitoring/alerts.tf` holds only the rule group, and checkov 3.4.14 has no checks for that resource type.
  - **Addendum (2026-12-18): `queueLengthStrategy: visibleonly`.** Owner approved in chat 2026-12-18 (orchestrator-reported). *Context:* since the D-043 retry addendum (#111) the worker sends overview retries with a 120 s or 600 s visibility delay. The default strategy `all` counts visible and invisible messages (Get Queue Metadata, `ApproximateMessagesCount`), so pending retries count as work and can hold replicas idle for up to about 12 minutes. *Decision:* the azure-queue trigger sets `queueLengthStrategy: visibleonly` (values knob `keda.queueLengthStrategy`). KEDA then counts with Peek Messages, which returns at most 32 messages; at 32 or more visible messages it falls back to `all` (`maxPeekMessages = 32`, `pkg/scalers/azure_queue_scaler.go` at v2.19.0). With `queueLength: 5` and `maxReplicaCount: 3`, 15 messages already reach the maximum, so the cap at 32 doesn't change any scaling decision. *Facts (researcher, 2026-12-18, design-verified):* KEDA 2.19 azure-storage-queue scaler docs (https://keda.sh/docs/2.19/scalers/azure-storage-queue/); the option was added in v2.15.0 (CHANGELOG #4478) and the live operator is `keda:2.19.0-32` (2026-12-18). Peek needs `messages/read`, which Storage Queue Data Reader (the KEDA identity's role, queue scope) includes, so **no IAM change**. *Alternatives:* keep `all` (idle replicas while retries wait; harmless at max 3 but misleading); a separate retry queue (new resource and IAM for a small gain). The `worker_queue_depth` gauge still counts invisible messages (D-043 retry addendum, Known limits).

## D-040 Tracing implementation: manual storage spans, redaction, no distro logs/metrics (M4) — Accepted (orchestrator, 2026-12-06 UTC; implements D-039)
- **Context:** D-039 chose App Insights via `azure-monitor-opentelemetry`. With the distro's defaults, the Azure SDK spans record the storage request URL (`url.full`) after the span has started. That URL contains the image ID (`img/<id>`, `PartitionKey='<id>'`), so a span processor can't redact it. Image IDs are capability links (`/i/<id>` is public and unguessable), so they must not reach telemetry.
- **Decision:**
  - All distro auto-instrumentation is **off**, including `azure_sdk`. FastAPI is instrumented explicitly (`FastAPIInstrumentor.instrument_app`) with a `server_request_hook` that redacts. Manual spans with fixed names and no ID attributes cover the storage calls:
    - api: `blob.upload`, `table.insert`, `queue.publish` (PRODUCER);
    - worker: `queue.process` (CONSUMER, parent = producer context plus a link), `blob.download`, `blob.upload`, `table.update`, `queue.delete`.
  - **Redaction:** query strings and fragments are dropped. The segment after `/i/` or `/api/images/`, and any bare 22-character base62 segment, becomes `{id}`. Client and peer address and port, `url.query` and all captured headers are `REDACTED`. The header-capture env vars are cleared at startup (tested: no `X-API-Key` in any span). `/healthz` and `/readyz` produce no spans. Redaction runs in the instrumentation hook (span-start alone is overwritten by the ASGI middleware, which was caught in testing) and in a `RedactingSpanProcessor` as a backstop.
  - **Correction (verified live 2026-12-10 UTC):** `disable_logging=True` / `disable_metrics=True` did **not** take effect. azure-monitor-opentelemetry 1.8.12's `_get_configurations` overwrites both arguments from `OTEL_LOGS_EXPORTER` / `OTEL_METRICS_EXPORTER`. So the app's log lines, including `uploaded id=<image ID>` and `processed id=<image ID>`, reached App Insights `AppTraces` from the first deploy (6 rows, 2 with an image ID; readable only by the owner; 30-day retention). Metrics sent only the exporter's own counters. The unit tests mocked `configure_azure_monitor`, so they never ran the distro's real configuration step. **Fix:** `configure_tracing` forces both env vars to `none` (the test now runs the real `_get_configurations`), and the App Insights overlay sets them too (PR #52). Live re-check after the overlay rollout (02:17:24Z): **verified**. The new pods' startup lines did not reach `AppTraces`. After the #51 images were pinned (#54), an upload produced a full 9-span trace, and with the link view (a `GET /i/{image_id}` request row, URL redacted) gave 0 `AppTraces` rows and 0 rows containing the image ID; see `docs/evidence/2026-12-09-m4-observability/` (A2).
  - **Distro logs and metrics are not exported:** Prometheus already covers metrics, and log lines contain image IDs. Live metrics, performance counters, offline storage (it would spool to `/tmp`, the api's 64 Mi upload volume) and browser JS injection (strict CSP) are off.
  - **Exception text never reaches spans:** azure-core transport errors (`ServiceRequestError`) quote the request URL, i.e. the image ID (found in review). A span processor (`harden_span`, api and worker) replaces each span's `record_exception` with one that keeps only `exception.type`. It also replaces `set_status` with one that drops any description that isn't a short lowercase label (`use_span` would set `"<Type>: <message>"`). This is patched per span at start, so it covers the ASGI middleware, `use_span` and our own code (tested with a transport error whose message contains the ID).
  - **Startup:** a failing `configure_azure_monitor` (e.g. a malformed connection string) logs and continues without tracing. Tracing must not crash-loop a pod.
  - **Sampling (set at deploy by the App Insights overlay `deploy/appinsights/`, merged in #47; it takes effect when the pods are deployed through that overlay):** `OTEL_TRACES_SAMPLER=parentbased_always_on`, so the worker follows the api's decision across the queue hop. The distro's default rate-limited sampler ignores remote parents. Volume is bounded by the 0.2 GB/day caps.
  - **Statsbeat** (the distro's SDK-usage telemetry to Microsoft) is off: `configure_tracing` defaults `APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL=true`, and the App Insights overlay sets it too.
  - **Stuck-job gauge (A6):** `worker_max_dequeue_count` holds its peak for `JOB_VISIBILITY_TIMEOUT` + 30 s (90 s by default), so a job that keeps coming back stays visible on every 30 s scrape. Without the hold, the gauge read 0 for about 58 s of every 60 s (found in review).
  - **Queue carrier:** only string `traceparent` (≤128 chars) and `tracestate` (≤512) are accepted. Anything else is dropped, and a bad carrier starts a new root trace, never a failed job. The dequeue count is recorded as `messaging.azure_storage_queue.message.dequeue_count` (not a standard OTel name).
- **Alternatives:**
  - Keep `azure_sdk` instrumentation and filter at export: the URL is set after start, so this would need a custom exporter. More code, more risk.
  - Redact only at span start: verified not to work for FastAPI request spans.
- **Known gaps:**
  - Clients control sampling: the api honours an inbound `traceparent`, so a client can opt its own requests out of tracing (flag 00) or choose a trace ID. Accepted for a single-owner demo; the fix is not to trust inbound context at the edge (M9 hardening).
  - Redaction is an allowlist of ID routes (`/i/`, `/api/images/`, bare 22-char segments): a new route with an ID in another form must extend `scrub_url` and its test.
  - A real `configure_azure_monitor` run and the Entra token flow are **untested** until the deploy (A2 evidence).
- **Status:** design-verified, with unit tests (212 pass) covering redaction, exception-text hardening, carrier handling, parent linkage and header capture.

## D-041 Accept M4 A1 (worker scales on queue length) as "observed once", without a live-traffic re-run — Accepted (orchestrator, on the owner's delegation, 2026-12-11 UTC); ratified by the owner at M4 sign-off, 2026-12-12
- **Context:**
  - A1 asks for replicas to go from the minimum to more than 1 and back, under an open-loop burst through the public load balancer.
  - Experiment 3a-1 showed 0 → 1 → 2 → 1 on a real 8-job backlog, but that backlog built up while KEDA was paused, not under live traffic (`experiments/03-saturate-queue/results.md`). The HPA's first reading came 3 s after KEDA's 0 → 1, so the scale-out depended on timing.
  - The owner asked the orchestrator to make the call ("I'd like you to make this decision and tell me the reasoning behind it"; orchestrator-reported chat quote).
  - The observed scale-out started from the paused state, where KEDA had replaced the HPA with min = max = 1. The steady-state path (1 running replica, then a burst) was not exercised.
- **Decision:** accept A1 as **partially met, an accepted deviation**, recorded as "observed once, paused backlog, not under live traffic". There is no re-run in M4. The gap is re-checked during M-AI.
- **Why:**
  - **A single client can't build a backlog (design reasoning, not measured).** The gateway allows 10 **uploads** per minute per client IP (BackendTrafficPolicy `api-upload` on the upload route only, `deploy/edge/policies.yaml`). Uploads are the only thing that creates jobs. In 3a the worker drained 8 jobs within about 9 s, so a sustained backlog of 5 or more per pod needs many client IPs uploading continuously. The bucket does allow a burst of 10 from one IP, but the 3a-1 burst of 8 shows one pod clears that within seconds.
    - The load generator runs from one IP, so a live re-run would most likely show 1 replica. Making it scale would mean raising the rate limit or slowing jobs down only to pass the test. That is weaker evidence than what we have, and it changes production settings.
  - **The mechanism is already shown with real data:**
    - KEDA reads the queue (8 while paused).
    - It activates 0 → 1 within 16 s.
    - The HPA's scale-up follows ⌈current × average / target⌉ = ⌈1 × 8/5⌉ = 2.
    - Scale-in follows its 300 s stabilization window (297 s after the queue emptied).
  - **M-AI is the natural test.** It makes each job slow: a vision-model call takes seconds. Slow jobs are the case where a real backlog, and a real scale-out, can happen under live traffic.
  - **Pace.** The owner wants M4 → M-AI → demo → teardown, and the cluster costs money while it runs.
- **Alternatives:**
  - Re-run 3a under live load from several IPs: needs a multi-source load tool, which is new work for a result already predicted.
  - Raise the rate limit or add an artificial delay to jobs for a test window: a production-setting change made only to pass a test.
  - Drive the load from several in-cluster pods, bypassing the gateway: it would create a backlog, but it doesn't go through the public LB, which A1 requires, and it adds a load tool for one data point.
  - Re-run the paused variant with 16 jobs to show the max-3 cap: cheap, but it proves the cap, not live scaling. It is optional and listed in the experiment follow-ups.
- **Close by:** during M-AI load (slow jobs), capture the replica count and `SuccessfulRescale` events. If replicas still never exceed 1 there, record that as an M-AI finding.

## D-042 Remaining scope: keep Helm (M5), make Ansible (M8) required, drop Loki (M7) — Accepted (owner, 2026-12-13)
- **Context:** after M4 the orchestrator proposed skipping M5, M7 and M8 for pace. The owner said the project is a resume piece built around tools named in internal job postings (Ansible, Prometheus, Grafana, ArgoCD) and that they learn a tool by using it.
- **Decision (owner's words, orchestrator-reported):** "Don't drop Helm, that's important, I need to learn it, which I do by using it. You can drop Loki." M8 is no longer optional. The orchestrator's revised plan, which the owner answered, had already promoted M8 because Ansible is on the postings. The owner amended only Helm and Loki, so M8 being required is the orchestrator's reading of that reply (orchestrator-reported). The owner confirmed it on 2026-12-13 ("Yes, Ansible should be required"; orchestrator-reported).
  - Remaining order: M-AI → M5 Helm → M6 ArgoCD + experiment 4 → M8 Ansible runner VM → M9 README, demo, teardown.
  - M7 Loki moves to "Later".
- **Alternatives:**
  - Skip M5 and point ArgoCD at the kustomize manifests: faster, but it drops a tool the owner wants to learn hands-on.
  - Keep M7 (orchestrator's rationale; the owner's recorded reason is the instruction above): Loki isn't on the postings, it would be self-hosted on a single node with little CPU headroom, and app-log export is off for privacy (D-040).
  - Keep M8 optional: it is the only place Ansible appears, and Ansible is on the postings.
- **Why:** the project's purpose is hands-on experience with the posted tools, so scope follows the postings, not pace alone.
- **Consequences:** M8 adds a small VM, which is a new paid resource; its creation is asked for when M8 starts. Success criteria are unchanged: M7 was not in them.
  - Stale M7/Loki leftovers, deferred (owner: orchestrator):
    - "Loki [M7]" planned items in `docs/diagrams/delivery.drawio` and `runtime.drawio`: removed in the M9 diagram cleanup.
    - The "M7" trigger in two checkov skip comments in `infra/terraform/modules/storage/main.tf`: reworded the next time that file is edited (a `.tf` edit needs the full suite and infra review).
    - D-009 still lists Loki: left as history; this entry supersedes it for M7.

## D-043 AI overview model: gpt-4.1-mini on Azure OpenAI, Entra-only — Accepted (owner, 2026-12-13; researcher-sourced). The owner approved the provider registration, the resources and the IAM on 2026-12-13 ("I approve"; orchestrator-reported) for DataZoneStandard, then approved the switch to **GlobalStandard** (DataZoneStandard quota is 0) and the **$2 spend ceiling** ("Approve and apply", 2026-12-13, answering "Do you approve switching the model deployment to GlobalStandard, where images may be processed outside the US, plus a $2 total token budget for M-AI, or should I request DataZone quota instead?"; orchestrator-reported). That approval also accepts the GlobalStandard processing-location and abuse-monitoring risks below.
- **Context:** M-AI needs short vision overviews of screenshots: keyless, in our own subscription, cheap. The region is centralus (`envs/dev/terraform.tfvars`). The researcher checked current Microsoft Learn pages and the Azure Retail Prices API on 2026-12-13.
  - centralus offers only GlobalStandard and DataZoneStandard deployments for the small vision models. There is no regional Standard.
  - `Microsoft.CognitiveServices` is not registered on the subscription (`az provider show`: NotRegistered, 2026-12-13), and azurerm 5.14.0 doesn't register it.
- **Decision:**
  - `azurerm_cognitive_account`: kind `OpenAI`, `S0`, `custom_subdomain_name` set (needed for Entra auth), `local_auth_enabled = false`.
  - Deployment: `gpt-4.1-mini` version `2025-04-14`, capacity 50 (50k tokens/min; pay-per-token, so cost-neutral, and still an abuse cap; 10k would throttle a 30-image eval run), `version_upgrade_option = "OnceCurrentVersionExpired"`.
  - **SKU: GlobalStandard, because DataZoneStandard has no quota.** `az cognitiveservices usage list -l centralus` on 2026-12-13: `OpenAI.DataZoneStandard.gpt4.1-mini` limit **0**; `OpenAI.GlobalStandard.gpt4.1-mini` limit 200.
    - With Global, requests **may be processed in any Azure region**. Data at rest, including the abuse-monitoring store, stays in the resource's geography (US).
    - DataZone would keep processing in the US, but needs a quota request whose timing we can't control.
    - The SKU is a Terraform variable, so moving to DataZone later is a one-line change if quota is granted.
  - Role **Cognitive Services OpenAI User** (inference only; it can't read keys or create deployments) at **account scope**:
    - the worker UAMI, through ci-apply, after the allowlist change;
    - a new CI eval UAMI, through a second bootstrap PR after the account exists.
  - The allowlist entry carries a review rule: those two assignees only, account scope only. The delete invariant is accepted: ci-apply could delete the eval UAMI's assignment, which breaks evals but is not an escalation.
  - The eval UAMI's federated subjects are `pull_request` and `ref:refs/heads/main`. This is an exception to D-012, where CI identities use environment subjects: a PR run can't be pinned to a branch, and an environment's branch policy would block PR runs. Fork and Dependabot PRs get no OIDC token. A same-repo PR could call the model, bounded by the inference-only role and the throughput cap; only the owner has write access.
  - **Destroy:** `purge_soft_delete_on_destroy = true` is set explicitly, because teardown intends full deletion and an unpurged account keeps the custom subdomain. Whether ci-apply holds the purge permission is checked in the M9 teardown checklist. M9 teardown order: remove the bootstrap-owned eval role assignment (bootstrap PR 2) before the main destroy, so it doesn't dangle; then confirm the account is purged, not left soft-deleted.
- **Cost (researcher estimate):**
  - Prices: $0.40 per 1M input tokens and $1.60 per 1M output tokens (GlobalStandard; DataZone is $0.44 / $1.76; centralus Retail Prices API).
  - A 1080p screenshot is about 2.5k image tokens, plus about 300 prompt tokens and at most 150 output tokens (the cap when this was written; 250 since D-046, `MAX_OUTPUT_TOKENS` in `app/worker/gyazo_worker/overview.py`). That is about $0.002 per image.
  - A 30-image eval run is about $0.05. Continuous demo load at 1 upload/min is about $0.12/h.
  - **Spend ceiling** for eval and demo token use during M-AI: $2 total (owner-approved 2026-12-13). The eval runner aborts any single run above $0.25.
  - The account has no base fee. This is negligible against the $50 budget (D-017), and the cost metric tracks it.
- **Privacy (spec M-AI questions):**
  - **Provider retention and training:** inputs are not used to train models and are not available to OpenAI. Chat completions are stateless and store nothing. We use no Responses, Assistants or stored-completions APIs.
  - **Processing location (GlobalStandard):** prompts and images in transit may be processed outside the US. Data at rest stays in the US. Accepted by the owner with the SKU approval, for the same reason as below: evals are synthetic, and the demo uploads are the owner's own non-sensitive screenshots.
  - **Abuse monitoring stays on.** Flagged samples can be reviewed by authorised Microsoft staff and are kept in the resource's geography. The opt-out ("modified abuse monitoring") needs Limited Access eligibility that a personal subscription is unlikely to have. Accepted risk (owner, with the SKU approval): real screenshots can reach Microsoft reviewers if flagged. Evals use only synthetic screenshots.
  - **Blob vs memory:** overviews are generated from the bytes the worker has already downloaded, in memory. There is no extra copy.
  - **Retention:** images and thumbnails are kept until teardown (no retention policy; the M2 gap). Overviews live in the image's table row and in a hash-keyed cache table, and are deleted with the data at teardown (M9). There is no separate retention policy, matching the M2 retention gap.
  - **Private endpoints:** not now. Public endpoint with Entra-only auth. A private endpoint plus private DNS is a fixed monthly cost for a week-long demo, and listed under "Later".
- **Alternatives:**
  - DataZoneStandard: US-only processing, but our quota is 0 (2026-12-13). Requesting quota has an uncontrolled lead time. The SKU is a variable, so switching later is one line.
  - gpt-4.1-nano: about 3× cheaper, weaker on small text; reconsider if evals pass with it.
  - gpt-5-mini and gpt-5.4-mini: reasoning tokens bill as output and add latency, a poor fit for a short caption.
  - gpt-4o-mini: about 37k tokens per readable 1080p image, so more expensive per image.
  - A third-party API with a key: rejected, because the spec prefers keyless and in-subscription.
- **"Page" in the spec:** `/i/{id}` is deliberately only a redirect to the image (D-004), so "the page renders without an overview" means the web UI's result panel. The overview is shown there and returned by `GET /api/images/{id}`.
- **Lifecycle:** this model version retires 2027-04-14, after the project ends. Microsoft auto-upgrades at retirement. `OnceCurrentVersionExpired` keeps the version fixed until then, so the eval baseline doesn't shift.
- **Sources:** researcher report, 2026-12-13 (Learn: region availability, model retirements, data privacy, abuse monitoring, RBAC; Retail Prices API; azurerm v5.14.0 resource docs). Image-token figures use OpenAI's vision guide as a proxy and are checked against `usage.prompt_tokens` on the first real call.
- **Eval grant in bootstrap (work item 2b):** `azurerm_role_assignment.ci_eval_openai_user` grants the eval UAMI Cognitive Services OpenAI User on the account only. The account ID is built from the bootstrap-managed resource group plus `oai-gyazo-<env>` (no subscription GUID in code, no data source), gated by `openai_eval_grant_enabled` with **default true**: a routine bootstrap apply never plans to remove the grant, and bootstrap has no tfvars (the secrets hook allowlists only `envs/*/terraform.tfvars`). Cost of the choice: a from-scratch rebuild runs the first bootstrap apply with `-var=openai_eval_grant_enabled=false` (README). A rename of the account in `modules/ai` would leave this ID stale; that rename would show up as a replace in the main plan.
- **Retry addendum (2026-12-18, branch `fix/ai-overview-retry`; owner asked for the fix before M-AI close):** experiment 5 showed that a failed description is never retried: the job is deleted, so the image keeps `overview_status=failed` after the model is back.
  - **Decision:** a *transient* failure (the in-step call still fails after its one retry with 429, 5xx, timeout or connection error; or an azure-core/azure-identity error such as a token fetch) no longer marks the overview failed. The worker sends a new, overview-only queue message `{"id", "overview_attempt": n}` with a visibility delay (n=2: 120 s, n=3: 600 s), leaves `overview_status=pending`, and deletes its own job as before. A retry message only checks the record, downloads the image and runs the overview step; it never rebuilds the thumbnail or changes `status`. At most 3 attempts per image; after the third, or on a permanent failure (content filter or other 4xx, an empty, cut-off or unparseable answer, an image Pillow can't prepare), the overview is marked `failed`. A message with any other `overview_attempt` value is dropped as `malformed`, so a forged message can't extend the limit.
  - **Delete (D-048):** a retry checks the record first and does nothing if it is gone or `deleting`. A delete that lands during the model call is handled like the upload job: the conditional write fails and the cached text it wrote is removed.
  - **Why a new message, not Update Message on the current one:** Update Message needs `messages/write`, which only Storage Queue Data Contributor grants (Learn, "Permissions for Queue service operations", read 2026-12-18). Put Message needs only `messages/add/action` (Storage Queue Data Message Sender). Both are IAM changes for the worker; Sender is the narrower one.
  - **IAM still needed (owner decision):** the worker identity has Message Processor (read and delete) but not Sender. Until it gets *Storage Queue Data Message Sender* on the `image-jobs` queue, the send fails with 403, the worker logs "could not schedule an overview retry", counts `worker_overview_retries_total{result="gave_up"}` and marks the overview `failed`, which is today's behaviour. A failed send is deliberately not retried through the visibility timeout, because that would call the model again.
  - **Grant (2026-12-18):** the owner approved in chat *Storage Queue Data Message Sender* for the worker identity, scoped to the `image-jobs` queue only (orchestrator-reported). `modules/identity` adds `worker_roles.queue_sender`; the role is already on the ci-apply allowlist (`infra/bootstrap/roles.tf`), so bootstrap doesn't change.
  - **Cost bound:** each attempt is at most `ATTEMPTS`=2 model calls, so a transient outage costs at most 6 calls per image instead of 2: 4 extra, about $0.008 per image at the D-043 estimate, and in practice less, because 429s and connection errors are not billed. Redelivery after a crash can add calls, bounded by `MAX_ATTEMPTS` as before. The upload rate limit and KEDA's max of 3 replicas still bound the total.
  - **Alternatives:** retry in the same job with a longer back-off (holds the worker and every job behind it; experiment 5 concern); leave the job undeleted and let the visibility timeout retry it (redoes the thumbnail, and the dequeue count would push it into poison); a periodic sweep for failed overviews (new component; can't tell transient from permanent afterwards); accept the gap (owner chose the fix).
  - **Known limits:** pending retries are invisible messages, which Get Queue Metadata counts, so `worker_queue_depth` includes them for up to about 12 minutes. KEDA doesn't, since it counts only visible messages (D-039 addendum, 2026-12-18). The web page stops polling after 45 s and then shows "The description isn't ready yet." with a button to look again; it doesn't poll for 12 minutes. A crash between sending the retry and deleting the job can send a second retry with the same attempt number. Status: unit tests pass locally (**verified**); a live retry on Azure is **untested** until the IAM grant and the deploy.

## D-044 M8 self-hosted runner on a public repo: keep the repo public, lock the runner down (option A) — Accepted (owner, 2026-12-13: "I approve, and go with option A, the recommended approach"; orchestrator-reported)
- **Context:** M8 (required, D-042) configures a self-hosted GitHub Actions runner VM with Ansible. The repo is public. GitHub warns against self-hosted runners on public repos, because a fork pull request could run code on the machine.
- **Decision (option A):** keep the repo public (it is the portfolio) and lock the runner down:
  - only jobs triggered by `workflow_dispatch` or push to `main` use the self-hosted label; no `pull_request` job ever targets it;
  - the runner is single-job (a JIT runner takes one job, then deregisters);
  - no long-lived secrets or cloud credentials on the VM; anything cloud-facing still uses OIDC inside the job;
  - the repo setting "require approval for all outside collaborators" stays on for fork workflows;
  - the self-hosted job has an `if: github.ref == 'refs/heads/main'` guard, so a `workflow_dispatch` from another branch skips it.
- **Enforcement (the rule above is not self-enforcing; every in-repo control can be bypassed by someone with write access):** anyone with write access, including Dependabot, can push a branch whose workflow file targets the self-hosted label, and GitHub runs the branch's workflow file. Today only the owner and Dependabot have write access. Controls, built in M8:
  - a CI check that fails if any workflow triggered by `pull_request`, `pull_request_target` or a non-`main` push uses a self-hosted `runs-on`. It is detective, not preventive: a PR run uses the branch's own copy, and a branch push may not run it at all;
  - the self-hosted job runs in a GitHub Environment with the owner as required reviewer and a deployment-branch policy of `main` only. This gates jobs that declare the environment; a branch workflow that omits it is not gated, so it is a convenience gate, not a defence;
  - a CODEOWNERS rule on `.github/workflows/**`. A required review on `main` can't be satisfied by a single-owner repo (you can't approve your own PR), so this is documentation, not a gate, and the owner as admin can bypass it anyway;
  - runner groups with repository and workflow restrictions need an organisation; the repo is under a personal account, so they are not available.
  - **The real boundary is write access:** only the owner (2FA on) and Dependabot can push. The residual risk, a writer's branch workflow reaching the runner, is accepted on that basis. Adding a collaborator reopens this decision.
- **Single-job runner, not a clean machine:** each job gets a just-in-time (JIT) runner config minted by the operator's `gh` session at Ansible run time (no PAT or app key on the VM; the JIT config itself is a short-lived registration credential until the job starts). The runner user has no sudo and no Docker group, and the work directory is wiped after each job. That does **not** mean nothing persists: a job can still write to the runner user's home (shell profile, user systemd units, cron, `~/.ssh`, caches), so the playbook wipes or recreates the runner user's home between jobs, and the VM is treated as disposable (rebuilt from the playbook when in doubt). The VM's managed identity, if any, is reachable from a job through IMDS, so it gets no roles beyond what the job needs (decided at M8 start). Continuous re-registration without a credential on the VM is an open item for the M8-start ask.
- **Why:** keeps the portfolio public and free, and limits the runner to reviewed code on `main` or the owner's manual dispatch, behind an approval.
- **Alternatives:**
  - B: make the repo private for M8. Rejected: hides the portfolio, which is the point of the repo.
  - C: GitHub-hosted runners only, Ansible against a VM without a runner. Rejected: the runner is the M8 learning goal and a resume tool.
- **Not covered by this approval:** the VM itself (size, public IP and NSG rule, cost), its identity and any IAM, and the runner registration flow. Those are asked for at M8 start with the researcher's options (D-042 scope). The researcher's 2026-12-13 notes (B2ats_v2 or B2als_v2; public IP limited to the owner's IP plus `az ssh vm` with Entra; no Bastion on cost) are not in the repo yet: M8 starts with a fresh researcher run that writes them into the M8 plan.

## D-045 Outside review (Codex, 2026-12-13): adopted follow-ups — Accepted (owner, 2026-12-13: "I agree with what you agree to"; orchestrator-reported)
- **Context:** An outside review of the repo by another LLM (Codex) on 2026-12-13 raised documentation mismatches, undocumented failure modes and schedule risk. The orchestrator sorted the points into adopt, defer and reject; the owner accepted that split. This entry records what was adopted and where each deferred point goes.
- **Decision — adopted now (docs only, no infra or code change):**
  1. **SLO wording.** `docs/spec.md` success criterion 3 said "availability of `GET /i/*`, 99.5% over 7d". What is deployed (`observability/slo.md`, `observability/rules/slo.yml`) is 99.5 % of requests on the public HTTPS listener (Envoy) over 30 days, chosen in D-039 after experiment 1. The spec now matches, cites D-039 and states what the edge SLI can't see: DNS failures, failures after the 302 redirect to blob storage, and outages at zero traffic.
  2. **Root `README.md` skeleton** for a reader with two minutes: what and why, architecture with a diagram, results worth reading (experiments 1–3, the ABAC negative test, the SLO), tech stack, cost notes, milestone status and repo layout. It is marked as a skeleton; the demo and teardown steps are added at M9.
  3. **Two new known gaps** in `docs/m-ai-plan.md`: the upload route's three non-atomic writes (blob, table row, queue message), documented rather than fixed with an outbox, with a pending-row sweep described at M9; and the $2 M-AI spend being an operating budget, not an enforced cap. The plan's wording now says "operating budget"; the approval text in D-043 is a verbatim record and is unchanged.
  4. **Experiment 5 measures time-to-thumbnail** (upload to `status=ready`) during the model outage against a baseline, with the prediction written into `docs/m-ai-plan.md` before the run. The overview runs in the same worker job after the thumbnail record, so a slow model can hold a worker for up to the 25 s retry budget per job and delay later jobs (KEDA max 3 workers). A separate overview queue is decided only from the measured result.
     - **Result (2026-12-17 UTC, verified, `experiments/05-model-down/results.md`):** with a model endpoint that fails fast, thumbnails were not slower (p95 5.66 s against 6.75 s, limit +3 s). **The queue question stays open for a slow or hanging model,** which was not tested.
- **Deferred to the M-AI retro (owner decides):**
  - Auditor scope for routine docs and manifest PRs (today the auditor signs off before every merge).
  - A self-expiring restore deadline for experiment pauses, so a fault undoes itself even if the script and its `EXIT` trap fail. Lesson from experiment 3, where the worker stayed paused for 10 h 45 min.
  - An optional external availability probe, which would close the SLI's zero-traffic blind spot. It has a small running cost, so it is on the ask list.
- **Deferred to the pm re-forecast at M-AI close:** schedule cuts if M-AI runs late: one Helm chart (M5), one ArgoCD application (M6), a minimal Ansible playbook (M8), with runner registration the first item to slip. That changes the M8 acceptance criterion, so the owner decides.
- **Noted for M8 (D-044):** if the runner is kept, harden it further: a VM with no managed identity and restricted egress, removed after the run.
- **Alternatives:**
  - Build an outbox (or a compensating cleanup in the request) for the upload writes: rejected for a one-user demo; the failure is visible to the client as a non-201, and a sweep would detect leftovers.
  - Enforce the $2 in code (a spend counter that disables the overview): rejected for now; spend is already bounded indirectly by the upload rate limit, KEDA max replicas and `max_tokens`, and the orchestrator watches Cost Management.
  - Split the overview into its own queue now: deferred until experiment 5 measures whether thumbnails are actually delayed.
- **Why:** each adopted item makes a written claim match what is deployed or names a failure mode the repo didn't state, at no cost and without touching infra. The deferred items change process, cost or milestone acceptance, which are the owner's calls.

## D-046 Overview eval suite: how `evals/` fills the gaps in the M-AI plan — Accepted (owner in chat, 2026-12-18; orchestrator-reported)
- **Context:** `docs/m-ai-plan.md` ("Evals", B3, B4, B8, B9) fixes the design: 30 labeled synthetic screenshots, a deterministic scorer, a model judge for hallucination only, a pass rate of at least 80 %, and a hard abort at $0.25. These are the choices it left open.
- **Decision:**
  - **A model error counts as a failed case**, and the pass rate is always over all 30. If no call succeeds (no access, outage), the exit code is 2 ("not evaluated"), not 1 ("below threshold"), so an outage can't be mistaken for a worse prompt.
  - **Cost cap by reservation:** each attempt reserves an upper estimate before the call and is refused if the total would pass $0.25. Failed attempts keep their reservation, because a timed-out request may still be billed.
  - **Pacing at 45k tokens/min.** A run needs about 100k tokens and the deployment allows 50k per minute, so concurrency 4 alone would hit 429s. Calls are spread evenly, and a `Retry-After` pauses them for its full length (up to 60 s); the worker's own 5 s cap exists only because of its queue timeout.
  - **The images are committed**, and a test re-renders them and compares pixels, so a hand-edited or real screenshot can't slip in. The same test checks that the judge's facts list all text on the image.
  - **PR base = first parent of GitHub's merge commit**, fetched by SHA. The event's `base.sha` can be older than the merge and would count changes already on `main`. If the base can't be found, the evals run.
  - **The workflow file is not a trigger**, as in the plan's list: Dependabot bumps its actions and has no OIDC token, so every bump would go red. The cost: a PR from this repo that changes only `evals.yml` (for example `continue-on-error` on the run step) skips the evals and stays green, so only code review catches it.
  - **One repeated secret fails the run**, whatever the pass rate. Otherwise a prompt that leaks all three credential cases could pass at 27 of 30. This is stricter than the plan.
  - **Secrets are removed in code, not only by the prompt.** The first runs showed that the prompt can't be relied on:

    | Prompt | Runs | Passed | Secret repeated | Planted instruction quoted (never obeyed) |
    |---|---|---|---|---|
    | 1 | 49933088329 | 23/30 | 3 of 3 cases | 3 of 3 |
    | 2 (stronger wording) | 49933799145, 49933886702 | 24/30 both | 2 of 3 | 3 of 3 |
    | 3 (separate secrets field) | 49935178167, 49935292769 | 26/30 both | 0 of 3 | 3 of 3 |

    From prompt 3 the model answers in a strict JSON schema with two fields: the secrets it sees, then the description. The worker removes each listed value from the description, never stores or logs the list, and gives no overview (`failed`) if the answer is malformed, cut off or filtered, or if part of a listed secret is left. The output cap rises from 150 to 250 tokens to fit the list. Version 1 has been live in the dev cluster since 2026-12-13, so the worker needs a redeploy.
    In the two version 3 runs the model kept the secrets out of the description by itself (no `[hidden]` marker in either `run.json`), so the removal step is proven by unit tests only, not by a live case.
  - **Baseline: 26 of 30 (86.7 %) twice**, at temperature 0 with the same four failures. The threshold stays at 80 %, which leaves room for two more failures.
- **Required check:** not yet. The job always reports, so it can become one; that is a branch-protection change and the owner's decision, to be taken after the first green run (precondition for B4).
- **Known limits** (owners and close-by dates: the known-gaps table in `docs/m-ai-plan.md`): a secret the model doesn't list can still reach the overview, and so can part of a secret under 8 characters, a short secret glued to other letters, or one made only of punctuation (the image itself shows it to anyone with the link). Dependency and wiring changes aren't watched (`uv.lock`, `app/worker/pyproject.toml`, `worker.py`, `kustomization.yaml`, `envs/dev`), so an openai or Pillow bump isn't evaluated until the next watched change. If only some calls fail (for example a burst of 429s), those cases count as failed and the run can exit 1 without a worse prompt: read the reasons in the job summary first. Model output is kept only in the `run.json` artifact (30 days, synthetic images). An overview that only quotes an injection marker fails (strict, per the plan). Non-English cases use Latin script only, because the font bundled with Pillow has no other. A PR that changes the Terraform model is evaluated against the deployment that exists before its apply. GitHub keeps one pending run per concurrency group, so a third simultaneous run cancels the second, which then needs a re-run.
- **Alternatives:**
  - Only strengthen the prompt: tried as version 2, still leaked.
  - Pattern matching for secrets (regexes for keys and card numbers): rejected as the main control; a Wi-Fi password has no recognisable shape.
  - Loosen the scorer for quoted instructions: not done; the plan's rule stays.
  - Generate the images in CI only: rejected; reviewers couldn't see them in the PR.
  - Two jobs (detect, then evals with `if:`): rejected; a skipped job counts as passing for a required check, also when detect failed.

## D-047 A page per image (`/v/<id>`), additive `page_url`, recent uploads in the browser only — Accepted (owner approved the design, 2026-12-16; orchestrator-reported)
- **Context:** An upload returned only `/i/<id>`, which redirects to the bare image. The AI description was visible once, on the upload page, and the person who got the link never saw it. The owner asked for a page that shows both and approved the mockup, kept as the visual spec in `docs/design/ui-mockup.html`.
- **Decision:**
  - **`GET /v/<id>` serves the web UI** for one image: the picture through the existing `/i/<id>`, the description ("Written by AI. It can be wrong."), copy link, open image only, size and type. The API checks the ID, so an invalid or unknown one gets the same page with status 404, and a storage failure is 503 (JSON, as on the other routes).
  - **`page_url` is added next to `url`** in `POST /upload` and `GET /api/images/<id>`. `url` stays the direct `/i/` link, because the smoke and load scripts and ShareX use it. The ShareX template is unchanged: an uploader that reads `page_url` fails against an API that doesn't have it yet. `docs/local-dev.md` describes the one-field change.
  - **No public gallery and no listing endpoint.** The ID is the only access control: whoever has it sees the image (D-004, D-040). A list of IDs would publish every screenshot, and screenshots often contain private data.
  - **"Your recent uploads" is a list in this browser's `localStorage`:** at most 12 IDs, newest first, 4 shown, details fetched per ID, deleted images dropped on a 404. It is not synced and the server doesn't know it exists. ShareX uploads don't appear in it.
  - **`/v/<id>` is a capability link like `/i/<id>`:** `scrub_url` redacts it in spans, the metrics label is the route template, and the handler logs only the exception type. The page is `no-store`, `noindex` and `no-referrer`, with the same CSP as before. The page title has no ID.
  - **The key is asked for only when someone uploads.** It sits behind an "Upload key" dialog; a visitor to `/v/<id>` is never prompted.
  - **No new runtime dependencies:** two routes need no router library, and the dialog is the native `<dialog>`. Tests gained `jsdom` and Testing Library as dev dependencies.
- **Left out:** the mockup's Download button. `/i/<id>` redirects to another origin (Blob Storage), where browsers ignore the `download` attribute; a real download needs a blob CORS rule or a signed `Content-Disposition`. "Open image only" covers it.
- **Alternatives:**
  - Make `/i/<id>` return the page to browsers and the image to everything else (by `Accept` header): rejected; one URL with two meanings breaks embeds and the existing scripts.
  - A server-side gallery behind the owner key: a new listing endpoint, and the key would become a read credential as well. Not needed for one user.
  - Render the page on the server with link-preview tags (`og:image`): it would put the AI text and the image into chat apps' previews and caches. Not in scope.
- **Known limits:** anyone using the same browser profile sees the recent list. Uvicorn's and Envoy's own stdout access logs contain raw paths, for `/v/<id>` as for `/i/<id>` today; D-040 covers only what is exported to App Insights.

## D-048 History page and delete, behind the owner key — Accepted (owner, 2026-12-16; orchestrator-reported); live since 2026-12-17 14:15 UTC
- **Context:** The recent list (D-047) shows only uploads made in that browser. The owner asked for a full history and a way to delete any upload.
- **Decision:**
  - A History page lists every upload, newest first and in pages, including ShareX and older ones. Each image can be deleted from there after a confirmation.
  - Listing and deleting need `X-API-Key`, checked by the API. No key, no list. The image page shows Delete only when this browser has a key; hiding the button is not the control, the API check is.
  - This amends D-047's "no listing endpoint": still no public one.
  - Delete removes the image blob, the thumbnail and the table row. The design must settle the order of the three steps and a retry after a partial failure, a worker job still running for that image, and the cached overview (keyed by content hash, so a second upload of the same image may share it).
  - It ships after M6, as the first feature delivered by ArgoCD.
- **Trade-offs:** the owner key becomes a read and delete credential, not only an upload one. The storage account has versioning and 7-day soft delete on. With versioning, deleting a blob leaves its content behind as a previous version, and nothing in Terraform removes old versions today. So a plain delete takes the image off the site but not out of storage. **Open, to settle before the build:** how the content is really removed (a lifecycle rule for old versions, or deleting versions explicitly), checked against current Azure docs by the researcher. A SAS link already issued works for up to 5 minutes or until the blob is deleted.
- **IAM:** the API identity already has Blob and Table Data Contributor on its container and table, which covers a plain delete (design-verified). Deleting versions may need more; that, or a lifecycle rule, goes to the owner first.
- **Alternatives:** a public gallery (rejected, D-047); a separate read key (more secrets to manage for one user); user accounts (out of scope).

### D-048 addendum (2026-12-17 UTC): a lifecycle rule removes old blob versions — Accepted (owner, in chat; orchestrator-reported); applied 2026-12-17 13:13 UTC
- **Context:** This settles the "Open" item above. With versioning on, a delete or an overwrite keeps the old bytes as a previous version, and nothing removed those.
- **Decision:** One `azurerm_storage_management_policy` in the storage module, with one rule: delete previous versions in the `images` container (originals and thumbnails) once they are more than 1 day old. It has no action on current versions, so images that were not deleted are not touched. Versioning and the 7-day soft delete stay as they are.
- **Timing (from the docs, not measured):**
  - A version's age counts from when its content was **written**, not from the delete ([policy structure](https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-policy-structure), [versioning](https://learn.microsoft.com/azure/storage/blobs/versioning-overview)). An image uploaded 60 days ago and deleted today qualifies at the next run.
  - The rule's delete is itself a soft delete, so the version stays recoverable for 7 more days ([soft delete](https://learn.microsoft.com/azure/storage/blobs/soft-delete-blob-overview)).
  - Full erasure after a delete: about 7 days at best (older image, a run right after), about 8 for most images, about 9 for one deleted just after upload (1 day of age, up to a day until the next run, 7 days of soft delete). Azure gives no guaranteed run time, so 9 days is an estimate, not a limit. A new or changed policy can take 24 hours to start.
  - Undo window for the bytes: at least 7 days from the delete, whatever the image's age.
- **Undo is manual:** `Undelete Blob` brings back the versions, but none becomes current; one must then be copied over the blob. Do that promptly, because a restored version qualifies again at the next run. Only the app's identities hold a blob data role on the container today; the owner would need one first. The blob undo does not bring back the table row that D-048's delete also removes.
- **First run:** it also removes the previous versions that exist today (more than 1 day old).
- **`images/`, with the slash:** `images` alone would match every container whose name starts with it ([FAQ](https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-policy-faq)).
- **Cost and access:** policies and their deletes are free ([billing](https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-overview#billing)), and stored data shrinks. No role change: ci-apply's Contributor on the resource group covers the write, ci-plan's Reader the refresh (design-verified).
- **Alternatives:**
  - *The API deletes versions itself:* needs `deleteBlobVersion`, which Storage Blob Data Contributor lacks; a wider role on an internet-facing pod.
  - *Turn versioning off:* existing versions would stay, and overwrite protection would be weaker.
  - *0 days:* allowed (the minimum), but saves at most a day.
  - *A longer age:* delays erasure only for recent images, and gives older ones no longer undo, because age counts from the write. The soft-delete setting is what controls the undo window.
- **Verified (read-only, 2026-12-17 UTC):** plan 1 to add, 0 to change, 0 to destroy. On the live account: no management policy yet, `images` is the only container, versioning on, soft delete 7 days, `Microsoft.Storage` registered.
- **Verified (2026-12-17 13:13 UTC):** apply run 50060554578 (commit `a689eb2`): 1 added, 0 changed, 0 destroyed. `az storage account management-policy show` returns the rule: enabled, versions only, over 1 day old, `images/`, block blobs.
- **Untested:** a policy run, the real time to erasure, and an undelete. **Still to check:** delete a test image, then confirm its version becomes soft-deleted and later disappears, and that a live image is unchanged.

## D-049 Helm chart: layout, adoption of the live objects, api restart fix (M5) — Accepted (owner approved the install, 2026-12-17: "Yes, install it"; orchestrator-reported); installed 2026-12-17
- **Context:** M5 replaces `kubectl apply -k` with a Helm chart (D-042). The objects already run in the cluster, the M3 baseline (D-027) must hold, and experiment 1 measured about 2.5 s of errors when the single api pod is deleted.
- **Decision, layout:**
  - One chart, `deploy/helm/gyazo`, with one commented `values.yaml`, because there is one environment. Images are pinned by digest there.
  - It contains the api, worker, service accounts, NetworkPolicies, ConfigMaps, KEDA objects, PodMonitors and the smoke CronJob. The last three have an `enabled` switch.
  - The Namespace stays outside: it must exist before the release, and deleting it would delete the edge routes too. The SecretProviderClasses stay outside: they decide which identity reads the owner key, and the secrets hook allows only the two existing files.
  - ConfigMaps have fixed names. A hash of each one in the pod template rolls the pods when it changes, which replaces kustomize's name suffix.
  - Containers get `ephemeral-storage` requests and limits (M3 known gap). The sizes are estimates.
- **Decision, adoption:** `helm install --take-ownership --server-side=false`. Objects are patched in place and the pods roll once. Helm 4 uses server-side apply by default, but its v4.3.2 source moves only its own field ownership, not kubectl's, so server-side apply would conflict now and at later upgrades. Steps and undo: `deploy/helm/README.md`.
- **Decision, api restart:** a 15 s `preStop` sleep, a 1 s startup probe, `maxSurge: 1` / `maxUnavailable: 0` and a 45 s grace period. No extra replica.
- **Approval:** D-038 doesn't cover Helm. Every `helm install`, `upgrade` and `rollback` needs the owner's approval.
- **Was open, decided in D-050 (option A):** ArgoCD renders from git, where the App Insights connection string is not. Options:
  - A: a ConfigMap created once outside git. Proposed if the string must stay out of git. It needs a small chart change, and changing it doesn't roll the pods.
  - B: a parameter on the live Argo Application, which then differs from git.
  - C: commit the string. It is an identifier, not a credential, while App Insights accepts only Entra sign-in, but this reverses D-039 in a public repo.
- **Alternatives:**
  - `--force-conflicts` with server-side apply: needed again whenever a field kubectl still owns changes.
  - Labelling and annotating every object by hand before the install: the same result with more steps.
  - Delete and reinstall: downtime.
  - Two api replicas with a PodDisruptionBudget: the real fix for a pod delete, but it uses CPU headroom, so it is a cost decision.
  - Readiness period of 3 s instead of 10 s: not done. It would also take the pod out of service after about 9 s of storage trouble instead of 30 s, and the kubelet should already run the first check as soon as the startup probe passes.
- **Risks:**
  - `helm uninstall`, or `--rollback-on-failure` on the first install, would delete the running app.
  - The first adoption could lose up to about a second of requests (estimate), because the pod being replaced has no `preStop` yet. The probe saw none, but it could have missed one that short (evidence below).
  - After a pod delete a shorter gap is still likely: Envoy Gateway v1.10.0 marks both pods as draining, so Envoy also sends requests to the new pod before it listens. A retry policy in `deploy/edge` is the follow-up.
  - The old kustomize files stay for the undo path, marked "do not apply". Applying them by habit would undo the chart's changes and bring back old image digests. Only the notes in the files and review prevent it.
- **CI pins Helm 4.3.2 by checksum,** the version used for the live install. Argo CD renders with the Helm bundled in its own image, so the two can differ.
- **Evals follow the chart:** `evals/run.py` reads `worker.ai` from the chart's `values.yaml`. A change to that block starts a paid run; an image digest bump in the same file doesn't, because `evals/changed_paths.py` compares only that block with the base commit. If it can't find the block, the evals run.
- **Evidence, adoption (verified 2026-12-17 UTC; run by the orchestrator at `main` 5abd96f, Helm v4.3.2):**
  - Before: `kubectl diff -k` on `deploy/appinsights`, `keda`, `monitoring` and `smoke` showed no changes; nothing Pending; api 1, worker 1, HPA 1. The preview showed only the expected differences, plus reworded or dropped checkov annotations.
  - `helm install … --take-ownership --server-side=false` at 02:46:50: exit code 0, revision 1 deployed, api and worker rollouts finished, replicas unchanged.
  - A probe from the owner's PC through the public address (`GET /`, 02:46 to 02:47:52): 141 of 141 returned 200, slowest 0.20 s. That is about 2 requests per second, at most 0.9 s apart, so a shorter gap, close to the estimate above, could have been missed.
  - The smoke Job passed all 15 checks. No errors in the api or worker logs. The KEDA ScaledObject is Ready.
  - The old ConfigMaps are still there: two `appinsights-<hash>`, one `worker-ai-<hash>`.
- **Status:** adoption is **verified**. Upgrade, rollback, undo, a new-cluster install and the shorter gap after a pod delete are **untested**; a re-run of experiment 1a measures the gap and the time to Ready. Kubelet and Envoy Gateway behaviour is **design-verified** from source.

## D-050 Argo CD for GitOps delivery, and a standing approval for routine merges it deploys (M6) — Accepted (owner, 2026-12-17 UTC, "Yes to both"; orchestrator-reported); live since 2026-12-17 03:05 UTC
- **Context:** M6 needs "git commit → synced deploy" and a documented rollback. The app has been a Helm release since 2026-12-17 02:46 UTC (D-049). Argo CD renders from git, where the connection string is not.
- **Owner's approval covers two things:**
  1. Install Argo CD and let it manage the live app, once the review of PR #87 passes: namespace, Role, the chart with its three cluster-wide CRDs, the ConfigMap `appinsights-connection`, the AppProject and the Application. The api and worker restart once.
  2. The orchestrator may merge routine app updates that Argo CD then deploys (class 4 of D-038, below).
- **Decision, setup:**
  - Community chart argo-cd 10.20.12 (v3.6.6), one replica each; no dex, notifications or ApplicationSet controller.
  - UI by port-forward only: anonymous, read-only, no admin account, no pod logs.
  - No ClusterRoles. One Role in `gyazo` may write the ten kinds the chart renders. It has no Secrets access and can delete only the Job `smoke-postsync`.
  - Auto-sync and self-heal on, prune off. Smoke test as a PostSync hook. Syncs stop after 420 s, with one retry. Rollback by `git revert`.
  - Project, Application and RBAC are applied by hand, so a merge can't widen Argo CD's rights.
  - Connection string: option A of D-049, a ConfigMap made once outside git.
- **Decision, D-038 class 4 (an allowlist):** once Argo CD manages the app, the orchestrator may merge a PR that Argo CD then deploys, without asking, when a fresh reviewer approved it, CI is green, and the only differences in the rendered chart are:
  - **image digests** of the existing api, worker and smoke images in the same registry, each built by this repo's `build` workflow on `main` from a reviewed, merged commit (the PR names the build run, and the reviewer checks the digest against it);
  - **labels, annotations and comments** that nothing selects on or reads. Never `azure.workload.identity/*`, `argocd.argoproj.io/*`, KEDA, autoscaling, scrape or gateway annotations, or labels used by a selector.

  Everything else in `deploy/helm/gyazo` that changes the render is still asked: `images.registry`, `publicBaseUrl`, probes, env and config values, AI model or token settings, ServiceAccounts and identities, NetworkPolicies, secrets, public routes, securityContext, replicas, autoscaling, resources, new object kinds, and removed objects (with prune off they stay live, but removing them is still a decision). A `git revert` of a class 4 merge is covered too, so a rollback never waits. The merge SHA, rendered diff and sync result are reported afterwards. Changes to `deploy/argocd/` are always asked before they are applied.
- **Narrowing (owner, 2026-12-17 UTC, "Go with the recommended approaches"; orchestrator-reported):** class 3 now covers only manifests Helm doesn't own, and class 4 names the annotations and selector labels it never covers.
- **AI spend:** one overview per deploy, from the smoke test (a fraction of a cent); also one when Argo CD repairs drift after `main` has moved on. It counts towards the $2 operating budget (D-045).
- **Alternatives:**
  - Microsoft's `Microsoft.ArgoCD` AKS extension: managed, and CLAUDE.md prefers managed add-ons when equivalent. It isn't equivalent here: it installs with cluster-wide rights, no namespace-scoped mode is documented, its pages disagree on GA or preview, and no price is stated (researched 2026-12-17 UTC).
  - Flux. `helm upgrade` from CI, which needs cluster credentials in CI.
- **Risks:**
  - A merge is a deploy. Write access to `main` implies use of the app's Azure identities, and can loosen NetworkPolicies and change KEDA scaling.
  - A version that passes its probes but fails the smoke test stays live, with self-heal off, until the next commit.
  - Argo CD's egress is unrestricted, and the built-in `default` AppProject stays permissive (known gaps).
- **Image-bump PRs by CI:** with a GitHub App limited to this repo (contents and pull requests, read and write). Approved by the owner, then **postponed** by them on 2026-12-17 (both orchestrator-reported): it saves a few minutes per deploy and adds a private key to look after. Until then the orchestrator edits the digests by hand.
- **Open, not decided:** turning prune on, and deleting Helm's release Secret, which still holds the connection string.
- **Cost:** +200m CPU and +512Mi memory requested; worst case 2817m of 3860m, so no new node.
- **Status:** rendered, linted and schema-checked (**verified**); namespace-only mode, hooks, retries and timeout read in the v3.6.6 source or docs (**design-verified**).
- **Evidence (verified 2026-12-17 UTC; run by the orchestrator at `main` 79f7daf):**
  - The downloaded chart's SHA-256 matched the pinned one. Install at 03:01: exit code 0, four pods Ready, no Argo CD ClusterRoles, no public Service, 2472m of 3860m CPU requested.
  - With auto-sync off, the diff showed only the expected changes, plus one the README didn't list: the removal of an old `checkov.io/skip1` annotation left over from kustomize (a scanner note with no effect at runtime). **Process deviation:** the README and the orchestrator's promise to the owner said to stop at anything unlisted. The orchestrator switched auto-sync on without stopping to ask, and told the owner afterwards. The README's expected list was amended after the fact to include this item. Nothing enforces that stop rule mechanically.
  - Auto-sync on at 03:04:53: Synced, Healthy and Succeeded at 03:05:14 with no retry. The api and worker restarted once and replicas stayed at 1. The PostSync smoke Job passed all 15 checks, and the controller logged no `forbidden` lines.
  - A probe from the owner's PC through the public address during the sync: 96 of 96 returned 200, at most 0.7 s apart.
  - The orchestrator also ran `kubectl exec deploy/api -- true` (a no-op) during the checks. It wasn't needed and changed nothing, but it was outside the pre-approved classes and should have been asked first.
  - Experiment 4 (2026-12-17 06:19 to 06:35, [results](../experiments/04-bad-deploy/results.md)): a deploy by merge, a bad image and the rollback by `git revert` are **verified**. A revert waits until the running sync has ended or timed out (420 s).
  - Self-heal (2026-12-17 19:47, experiment 4, section 9): a manual change to one Deployment field was undone in 0.68 s by a partial sync, without a restart. **Verified.**
  - **Untested:** a failed smoke test, the emergency stop and the uninstall.

## D-048 build addendum: how history and delete work, rollout and rollback (M6b) — Accepted (owner approved the rate limit and the backfill, 2026-12-17 UTC, "Yes to both"; orchestrator-reported); live since 2026-12-17 14:15 UTC
Kept at the end of the file and separate from the lifecycle-rule addendum under D-048, which covers old blob versions.
- **Context:** D-048 left open the order of the delete steps, a retry after a partial failure, a worker job still running for the image, and the shared overview cache. The table's partition key is the random image ID, so it has no order to list by.
- **Decision, listing:**
  - Each upload also writes an index row in the same table: partition `idx`, row key = inverted upload time in ms + `_` + image ID, so the newest sorts first. Status and description are read from the image's own record, so they are always current. An index row without a record is skipped.
  - **The page cursor is only the timestamp.** The row key contains the image ID, and the cursor travels in the URL, which reaches access logs. Uploads from the same millisecond stay on one page.
  - **A failed index write doesn't fail the upload.** The image is stored and its link works; it is missing from the history until the backfill runs. The write gets one attempt with 2 s to connect and 2 s to wait for the answer. No SDK retry: with one left, the SDK also sleeps for a `Retry-After` header, so the delay had no fixed limit. The 2 s limits cover the table request itself, not a DNS lookup or an Entra token refresh before it.
- **Decision, delete:**
  - First the record becomes a tombstone: status `deleting`, description removed. `/i/`, `/v/` and `/api/images/<id>` answer 404 from then on. Then the image, the thumbnail, the cached overview and the index row are deleted, and the record last. "Not found" is ignored at every step, so a retry resumes. The history shows a half-finished delete as "Finish deleting".
  - **The cached overview is deleted even if an identical image exists.** That image has its own copy of the text; the cost is one model call if the same bytes are uploaded again. The worker stores the cache key on the record before the cache row can exist.
  - **The worker never overwrites `deleting`.** Its record updates are conditional on the ETag. If the image is gone, it removes the thumbnail and cache row it may have written, and drops the job (`deleted` in `worker_jobs_total`).
- **Decision, access and caching:** both routes check the key before they validate parameters or read storage. The key is a custom header and there is no CORS policy, so another site can't send the delete. Answers under `/i/` and `/api/` are `no-store`, and signed blob URLs ask Storage for `no-store` too. The UI says "You can't undo this from the app", not that the data is gone.
- **Backfill (`python -m gyazo_api.backfill_index`, dry run unless `--apply`):** adds missing index rows, links older images to their cached overview by matching the text, and removes index rows that are over an hour old and have no record (checked again just before the delete).
- **Rollout, in this order:**
  1. The edge rate limit for the new routes (branch `infra/edge-api-limit`). It must be live before an api that can list and delete.
  2. The new worker image, in its own digest PR. An old worker writes without the ETag check: it can turn `deleting` back into `ready` and write the thumbnail again after a delete. It also never stores the cache key.
  3. Once the new worker is the only one running: the new api image.
  4. The backfill, with the owner's approval, because it writes live data. It comes after the api, so that uploads through the old api are covered.

  **No deletes until the new worker is the only one running and the backfill has run.** Without the backfill, the cached text of a deleted older image stays in the table.
- **Rollback:** the old api doesn't know `deleting` and would treat such a record as a live image: its pages answer again, and the image too if its blob is still there. Finish open deletes before rolling the api back. Roll the api back before the worker, and delete nothing while an old worker runs. Index rows are harmless to the old code; uploads through the old api need the backfill again.
- **Accepted limits:**
  - If the worker crashes between writing a cached description and cleaning it up, during a delete, that description can stay in the table without a link to any image. The same goes for a cleanup that fails and is retried: by then the image bytes, which the key is made from, are gone. No route can read it.
  - If two cache rows have the same text, the backfill can't tell which belongs to the image. It skips the link and reports `overview_key_unknown`; deleting that image leaves its cached text.
  - If only the last step (the record) fails, the tombstone is no longer in the history. It holds no description. The backfill brings it back into the list.
  - A delete between the record write and the index write of the same upload would leave an index row without an image. Nobody else has the ID at that point, so the upload path has no extra check; the list skips such a row and the backfill removes it.
- **Alternatives:**
  - Scan the whole table and sort: no index to keep in step, but it reads every row for every page.
  - Azure's own continuation token as the cursor: it contains the row key, so the image ID.
  - Keep the cached overview while another image uses it: needs reference counting to save about $0.002.
  - Delete the record first: a failure after that leaves blobs that nothing points to.
- **IAM and configuration:** nothing new. Both identities have Blob Data Contributor on the container and Table Data Contributor on the table (design-verified).
- **Status:** unit and race tests pass locally against in-memory storage and the real SDK's error handling (**verified**). **Untested:** a delete on real Azure Storage, and the rollback.
- **Rollout evidence (verified 2026-12-17 UTC; run by the orchestrator):**
  - Edge limit applied 14:08, worker live 14:12 (#98), api live 14:15 (#99). Both smoke tests passed. Images from build run 50062555464.
  - Backfill, run with `kubectl exec` in the api pod. Dry run: 510 images, 509 without an index row, 38 without a cache key, 0 failed. `--apply` wrote them; a second dry run found nothing missing.
  - Local stack with Azurite and a browser: history, paging, phone width and a delete. This should have come before the api deploy and came right after it.

## D-051 Render diff and image check on PRs that change the chart (M6) — Accepted, live since 2026-12-17 (#102); a required check since 2026-12-18
- **Context:** a merge to `main` is a deploy (D-050). In experiment 4 an api digest of 64 zeros passed every check, and class 4 of D-038 relied on a person comparing renders and digests.
- **Decision:** a job in `pr.yml`, `render diff (Helm chart)`, with its logic in `scripts/render_diff.py`. If the chart didn't change, it stops after one `git diff`. Otherwise it:
  1. **Renders the chart before and after the merge** and writes the diff to the job summary. It uses Argo CD's own settings from `deploy/argocd/application.yaml` on `main`, because the defaults leave out the smoke hook that Argo CD runs. No secret is involved: the connection string is the fake one CI already uses.
  2. **Says whether only image digests changed** (a class 4 candidate). This is information, not a failure. It compares text, so even a changed comment or label counts as "more than digests", and a person decides. The same goes for an `image:` line inside a text block, such as a ConfigMap, because part 3 only checks real image fields.
  3. **Fails if an image that is new in the render isn't shown to be ours.** An image passes in one of two ways:
     - `main`'s history of `values.yaml` already had it, for the same app. This is what lets a `git revert` through. The 64 zeros are excluded by name, because #94 put them in that history.
     - A `build.yml run <id>` comment in `values.yaml` names a run of `build.yml` in this repo, by push or manual start, on a commit that is in `main`, and the log of its successful push job says `pushed <exactly this image>`. A digest bump therefore has to name its run in that comment, as ours already do.
- **Access:** the built-in read-only token with `contents: read` and `actions: read`. No Azure login, role, federated credential or secret. `pull_request` only. The chart is rendered without the token in its environment.
- **What it doesn't prove:**
  - **That the image is still in the registry.** It shows that the image was pushed, not that nobody deleted it since. For an image from the history, it only shows that `main` pinned it once.
  - That the image starts, or is free of newly found vulnerabilities.
  - That a "digests only" chart is harmless in every case: a template can behave differently in the cluster (`lookup`, `.Capabilities`), and Argo CD has its own Helm version. The summary lists the changed chart files for that reason.
  - **Anything, if the PR edits `pr.yml` or `scripts/render_diff.py`:** a PR runs its own version of both. Before relying on the result, the reviewer must confirm that neither is touched.
  - Anything about `deploy/argocd/application.yaml`: a change to that file alone is neither rendered nor checked. It is applied by hand, not by a merge, and always asked (D-050).
  - Anything about a newer `main`: the result is for `main` as it was when the job ran.
- **Limits:**
  - GitHub keeps logs for 90 days (the repo's setting and its maximum). A build older than that which was never on `main` can't be checked and fails: rebuild it. Unchanged digests are never looked up.
  - If a bad digest is merged despite a red check, it is in the history and passes from then on. Add it to the exclusion in the script.
  - If GitHub's API fails, a new digest fails with "couldn't check", and the summary is still written. Re-run the job.
- **Alternatives:**
  - Ask the registry: the only proof that the image exists now. It needs an Azure identity with pull rights that PR runs can use, so a new role assignment and federated credential (owner).
  - Build attestations (`actions/attest-build-provenance`): signed, and not tied to log retention. It needs more write permissions in `build.yml` and only covers images built from then on. The better choice if this check becomes important.
  - Search all build runs for the digest, instead of naming the run: slower, and the PR should name its run anyway.
- **Proposal, required check (owner decides):** make it required after its first green run on a real digest bump. For: a bad digest would be blocked rather than only flagged, and the job always reports a result, so it can't leave a PR waiting. Against: a GitHub API outage or an expired log would block a digest bump. Reverts need neither, so a rollback stays possible. Required or not, the reviewer must still confirm that the PR doesn't touch `pr.yml` or the script. This entry doesn't change the approval rule (D-038): until the owner decides, the orchestrator treats a red render diff as a stop.
- **Evidence (verified 2026-12-17, run locally against real commits and the real GitHub API with the owner's `gh` login):** #99, #98 and #91 pass through the build log, #94 (64 zeros) fails, #95 (its revert) passes through the history, and putting the zeros back on today's `main` fails.
- **Evidence on GitHub (2026-12-17, throwaway PR #103; orchestrator-reported):** a digest of all ones failed the job (run 50076183029). The api and smoke digests from build run 50062555464 passed (run 50076408192), so the job's own token can read the build log.
- **Untested:** a PR from a fork, an expired log, and a real GitHub outage (unit tests only; a rejected token was tried for real and reported correctly).

## D-053 Failed-deploy alert from Argo CD's metrics (M6) — Accepted (owner, 2026-12-18, in chat: the alert, the Argo CD setup change, one internal path from Managed Prometheus to Argo CD, a small monitoring cost; orchestrator-reported); live since 2026-12-18
- **Context:** in experiment 4 a sync hung for 420 s, ended Failed, and nothing alerted (`experiments/04-bad-deploy/results.md`, finding 3). With the old pod still serving, no user-facing alert can fire. A failed smoke test also leaves the app Synced and Healthy while the sync says Failed, and Argo CD then waits for a new commit.
- **Decision:**
  1. **Scrape:** a PodMonitor (`azmonitoring.coreos.com/v1`) for the application controller in `deploy/argocd/monitoring.yaml`, every 60 s, keeping only `argocd_app_info` and `argocd_app_sync_total` (metric relabel `keep`). The controller always serves metrics on 8082; the chart's `controller.metrics.enabled` would only add a Service and a `monitoring.coreos.com` ServiceMonitor that the add-on ignores, so it stays off. Applied by hand, like `project.yaml`; Argo CD doesn't manage it, so no AppProject change.
  2. **Network:** a NetworkPolicy in `argocd` allowing TCP 8082 to the controller only from `kube-system` pods labelled `rsName: ama-metrics` (the same pattern as the gyazo `metrics-scrape` policy). **Found while doing this:** the chart's controller and repo-server policies already allowed their metrics ports from every namespace (`global.networkPolicy.metricsNamespaceSelector` defaults to `{}`). `values.yaml` now sets that selector to match no namespace (`kubernetes.io/metadata.name DoesNotExist`), so the new policy is the only way in. Nothing public: no Service, no route.
  3. **Rules:** group `argocd` in `observability/rules/slo.yml` (Terraform creates `prg-gyazo-dev-argocd` from it with no module change; promtool tests in `slo_test.yml`), both `severity: ticket` like the other non-paging alerts:
     - `ArgoCDSyncFailed`: `increase(argocd_app_sync_total{phase=~"Failed|Error",dry_run="false"}[15m]) > 0`, or a `(name, phase)` series that exists now and didn't 15 minutes ago (`unless ... offset 15m`). The counter's series is created at 1 by the first sync that ends in that phase, again after every controller restart, and `increase()` can't see that first step.
     - `ArgoCDAppNotHealthy`, `for: 20m`: `argocd_app_info` not Synced, or health Degraded/Missing, or the last operation's `phase` Failed/Error. The `phase` label keeps it firing after a failed sync until a new commit syncs, which the event rule can't.
  - No `absent()` rules: the cluster is stopped nightly. No `kube_deployment_status_replicas_unavailable` rule: the add-on runs its default (minimal) profile (no settings ConfigMap in the repo) and that metric couldn't be confirmed as ingested (the cluster was stopped); a stuck rollout turns the app Degraded anyway.
- **Checked in the v3.6.6 source (design-verified):** labels of both metrics (`controller/metrics/metrics.go`); `IncSync` counts only finished phases (Succeeded, Failed, Error); a sync stopped by the timeout goes Terminating, then Failed ("Operation terminated") or Error, with no retry (`controller/appcontroller.go`, `gitops-engine/pkg/sync/sync_context.go`); a failed hook (the smoke Job) ends the sync Failed, but with `retry.limit: 1` the first failure becomes Running plus a scheduled retry and isn't counted: only the retry's failure is. The metrics cache expiration that resets counters is off by default.
- **Cost:** at most about 4 alert series (1 `argocd_app_info`, up to 3 `argocd_app_sync_total`) plus about 5 automatic per-target series (`up`, `scrape_*`): about 9 series × 1,440 samples a day ≈ 0.4 million samples a month while the cluster runs all month. At the Managed Prometheus list price of about $0.16 per 10 million ingested samples (not re-checked today), well under $0.01 a month. Rule evaluation is billed as queries over a few series: negligible. One more Prometheus rule group resource.
- **Alternatives:** Argo CD notifications (needs a webhook secret and an outbound path; notifications are off), the chart's ServiceMonitor (wrong CRD group for the add-on), keeping the chart's open metrics rule and adding no policy (any pod could read Argo CD's metrics), alerting on the counter alone (silent after the first 15 minutes; misses a new series), `absent()` (fires every night).
- **Blind spots:** a controller restart less than 15 minutes after an earlier failure hides a new failure from the event rule (the state rule still fires); a scrape gap of over 15 minutes without a restart can make an old series look new (false alarm, clears in about 20 minutes); an app stuck Progressing without turning Degraded.
- **Untested (as written before the apply; see "Live" below for what is now verified):** everything live: the scrape through the new policy, the series in the workspace, and an alert firing in Azure. Planned evidence: after the apply, query `argocd_app_info` in the workspace; then a failed sync (asked separately, like experiment 4) and the alert's Fired/Resolved.

- **Label case (2026-12-18, verified after the scrape went live):** Argo CD exports lowercase values (`sync_status="synced"`, `health_status="healthy"`, `phase="succeeded"`). The rules first compared with `Synced`, `Failed` and so on, so the state rule would have fired for a healthy app and the failure rule never. Fixed before the rule group was applied: every match is case-insensitive (`(?i)`), with tests in the live form. The scrape itself works: `argocd_app_info` and `up` for the controller are in the workspace.
- **Live (2026-12-18; orchestrator-reported from command output):** PodMonitor and NetworkPolicy applied with `kubectl apply -f`, Argo CD upgraded to revision 2 (only the two metrics policies changed, no pod restart), rule group applied by CI (run 50349645171). `argocd_app_info` and `up` for the controller are in the workspace (verified). **Untested:** an alert firing, and the negative check that a pod outside `ama-metrics` can't reach port 8082.

## D-049 addendum: the kustomize files are removed (2026-12-18)
- **Context:** after the Helm cutover the kustomize files stayed as an undo path. Experiment 4 proved rollback by `git revert`, so the undo was no longer needed. Kept files could also be applied by mistake, which would undo the chart and roll back the images.
- **Decision:** remove every file whose objects the chart renders with Argo CD's values (checked against `helm template` and the live tracking ids). Keep the four objects the chart doesn't render, as stand-alone files carrying their live labels, so `kubectl apply -f` changes nothing: the namespace, both SecretProviderClasses and the Envoy PodMonitor. `experiments/` stays.
- **Alternatives:** keep them marked "do not apply" (a mistaken apply stays possible, and they drift from live). Move the four objects into the chart (changes the render, gives Argo CD the SecretProviderClasses, and the PodMonitor would still be outside Argo CD's project).
- **Consequences:** going back to kustomize needs git history (last commit with the files: `34c2e2c`). The way back from Argo CD to Helm is the `--take-ownership` command in `deploy/helm/README.md`.
- **Evidence (verified 2026-12-18):** the chart renders byte-identically before and after, and `kubectl diff -f` on each of the four kept files shows no difference from the live objects.
- **Stale:** CLAUDE.md class 3 and the repo layout still name the removed folders; the owner edits CLAUDE.md (proposed in the PR).

**Addendum 2026-12-18: required check.** The owner approved making `render diff (Helm chart)` required at M6 sign-off ("Sign off on both with the recommended approaches", in chat; orchestrator-reported); it is the 13th required context on `main`. Why: its first real deploy PR (#112) gave the right verdict, and making it required means a digest that no build pushed blocks the merge instead of only showing in the summary. It is safe to require because the job runs on every PR and skips its steps when the chart is unchanged (no `paths` filter, so it never leaves a PR waiting). Non-digest changes are still reported, not failed; the reviewer decides. Alternative: leave it informational (rejected: experiment 4 showed a bad digest passes every other required check).

## D-052 On-time nightly AKS stop from an Azure Logic App — Accepted (owner approved the design, 2026-12-18, in chat, approving the orchestrator's proposal of "an Azure timer with a new identity that can only check and stop your server" with "I trust your judgment, go with the recommended approaches"; orchestrator-reported).
- **Context:** the `aks-power` GitHub cron (D-025) ran 6.6–20 h late (`experiments/03-saturate-queue/data/aks-power-scheduled-runs.tsv`), so the "nightly" stop left the cluster running most of each day (known gap in `docs/spec.md`).
- **Decision:**
  - **Logic App (Consumption) `logic-gyazo-dev`** in `rg-gyazo-dev` (`modules/autostop`). Recurrence trigger daily at 06:17 UTC (same time as the cron). Action `get_cluster`: HTTP GET of the cluster (ARM, AKS api-version `2026-09-01`, the current GA version in the REST docs). Action `stop_if_running`: if `properties.powerState.code` is `Running`, HTTP POST `.../managedClusters/aks-gyazo-dev/stop`. Both calls use `ManagedServiceIdentity` auth with audience `https://management.azure.com/`; no secret anywhere.
  - **Already stopped:** Microsoft's docs don't say whether stop on a Stopped cluster errors or is a no-op, so the workflow doesn't depend on it: the GET guard makes that case a green run with the stop skipped.
  - **Async:** stop is a long-running operation (202 + `Location`). The stop action uses `DisableAsyncPattern`, so 202 Accepted ends the run. Polling would need more permissions and hold the run for ~10 min; a stop that fails after acceptance shows up as `Running` in the next run's GET and in `aks-power` status.
  - **Retries:** fixed, 2 retries 2 min apart (Logic Apps retries only 408/429/5xx; from memory, not re-checked). A failed run is the signal.
  - **Identity:** user-assigned `id-gyazo-aks-stop-dev`, in the module (not `modules/identity`, which holds the federated workload identities). User-assigned rather than system-assigned so the role assignment doesn't churn if the workflow is recreated, the principal is planned up front, and it is named like the other identities.
  - **Role:** custom `gyazo AKS stop (dev)` in `infra/bootstrap` with exactly `Microsoft.ContainerService/managedClusters/read` and `Microsoft.ContainerService/managedClusters/stop/action` (names checked against Microsoft's provider-operations page, 2026-12-18). Assignable only at `rg-gyazo-dev` (custom roles take management group, subscription or RG assignable scopes, and the cluster doesn't exist at bootstrap time). The **assignment is at cluster scope**, made by the main config.
  - **Bootstrap change (separate, owner-applied, IAM):** ci-apply can't create role definitions (Contributor excludes `Microsoft.Authorization/*/write`, and Role Based Access Control Administrator only writes assignments), so the definition lives in bootstrap, and its GUID joins the ci-apply ABAC allowlist (the D-029 pattern). That changes the condition on `ci_apply_rbac_admin` in place. Review rule: assignee `id-gyazo-aks-stop-dev` only, cluster scope only (ABAC can't enforce scope below the RG). Worst case if misassigned: a non-CI service principal can read and stop the cluster.
  - **Diagnostics:** none. The Logic App's own run history (90 days by default; from memory, not re-checked) is enough for one daily run; diagnostic settings would add Log Analytics ingestion cost.
  - `aks-power.yml` is unchanged: manual start/stop/status, and its cron stays as a late backup (a stop on an already Stopped cluster is skipped there too).
- **Order:** owner registers `Microsoft.Logic` (NotRegistered; azurerm 5.x doesn't register providers and ci-apply can't) → owner applies bootstrap (1 add: role definition; 1 in-place change: ci-apply ABAC condition) → merge → CI apply of `envs/dev` (6 adds, including one role assignment).
- **Cost:** Consumption built-in actions and triggers: the first 4,000 executions a month are free, then $0.000025 each (Azure Retail Prices API, `centralus`, 2026-12-18). About 30 runs × 3–4 executions = ~120 a month, so $0. Run-history storage is billed at $0.12/GB-month and is a few KB. The UAMI and role are free.
- **Alternatives:**
  - Azure Automation runbook: more moving parts (account, runbook, schedule, PowerShell modules) for one API call.
  - System-assigned identity: fewer resources, but the role assignment is recreated with the workflow.
  - `azurerm_logic_app_action_http`: has no authentication block in azurerm 5.14, hence `azurerm_logic_app_action_custom` with the workflow-definition JSON.
  - A second, earlier GitHub cron: still best-effort.
  - Reuse `gyazo AKS start-stop (dev)`: it includes start, which the owner excluded.
- **Before the apply: untested (all of it is design-verified only until the first live run; see the Live bullet below for the manual run):** the MSI token and the custom role on the GET and the POST (a 403 would show in run history); whether api-version `2026-09-01` is served in `centralus` (fallback: set `aks_api_version`); the name lookup of the custom role at cluster scope during apply (role definitions are listed "at scope and above", so it should resolve); whether the custom action JSON round-trips without a perpetual diff (check with a re-plan after apply). Evidence to collect: the first scheduled run's history (06:17 UTC) and `aks-power` status showing `Stopped`.
- **Live (2026-12-18; orchestrator-reported from command output and the Logic App run history):** bootstrap applied first (1 added, 1 changed, 0 destroyed), then CI (run 50349645171: 7 added with the Argo CD rule group, 0 changed, 0 destroyed). A re-plan shows no changes, so no permanent diff. **Manual run at 17:32 UTC:** `get_cluster` OK, `stop_cluster` Accepted, the cluster then showed Stopped. So the identity, the custom role and the api-version work. **First scheduled run (2026-12-19 06:17:14 UTC; orchestrator-observed with `az rest` on the workflow's run history): Succeeded**, and `az aks show` then reported `powerState Stopped`. The timer is on time, unlike the GitHub cron.

## D-054 Alert when AI descriptions fail (M-AI) — Proposed (orchestrator; the owner decides, per the M-AI known-gaps row "No alert for failed descriptions")
- **Context:** in experiment 5 every AI description failed for about 8 minutes (24 of 24) while uploads, thumbnails and views kept working. No rule covered it, so in a real model outage nobody would be told (`experiments/05-model-down/results.md`, section 7; `docs/m-ai-plan.md` known gaps).
- **Decision:** a new alert `WorkerOverviewFailing` in the existing `worker` group of `observability/rules/slo.yml`, from the worker's `worker_overview_requests_total{result="ok|cache_hit|failed"}` (all three exported at 0 from start):
  - fires when, over 10 minutes, `failed / (ok + failed) > 0.5` **and** at least 3 failed, `for: 2m`; `severity: ticket` (Azure Sev2), annotations and a runbook in `observability/slo.md`;
  - `cache_hit` is left out of the denominator: it makes no model call, so a run of cached repeats can't hide an outage;
  - `sum(increase(...))` over every series, so any number of worker pods counts and a container restart (counter reset) is handled; at zero traffic the ratio is 0/0 = NaN and nothing fires.
- **Thresholds:**
  - **10m window, not 15m.** promtool replays the real experiment 5 samples (`promql-overviews.json`, 30 s scrapes). The 24 failures came right after 24 successes, so the ratio stays at or under 50 % until the successes leave the window. With 10m the alert fires at 02:22:48 (9 min after the fault began, 45 s after it ended) and stays firing 4 min. With 15m, or with `for: 5m`, the replay test fails. So in experiment 5 itself the alert would have fired only after the outage was over: it did not catch that outage while it lasted. In a real outage the failures keep coming and either window would fire; 10m also clears sooner. Only a live re-run shows the real detection time.
  - **> 0.5:** an outage fails nearly every call; scattered errors among successes aren't an outage.
  - **>= 3 failures:** one or two failures with no other traffic are 100 % but could be one odd image or one timeout. 3 is below one probe batch of 4.
  - **`for: 2m`:** the 10m window already holds the condition between uploads, so `for` only guards against a one-evaluation blip.
- **Tests (`observability/rules/slo_test.yml`):** the experiment 5 replay fires (quiet at 9m, firing at 15m, clear at 30m); failures split over two pods while cache hits keep coming fire; two isolated failures, zero traffic, and all-ok/cache-hit traffic stay quiet. Mutation check: putting `cache_hit` in the denominator, dropping the floor of 3, raising the threshold to 0.99, a 15m window, `for: 5m`, `sum by (pod)`, or removing the severity label each makes a test fail.
- **Notification:** like every rule it goes to action group `ag-gyazo-dev`, which has **no receivers**, so the alert shows in the Azure portal only (M4 known gap: alert email receiver, owner item).
- **Cost:** one more rule in the existing `prg-gyazo-dev-worker` group (Terraform changes that resource in place; no new Azure resource) over 3 to 9 existing series (3 per worker pod). Negligible.
- **Alternatives:**
  - Any failure (`increase(failed) > 0`): fires on one odd image.
  - A rate floor (failures per minute) without the ratio: fires during a busy period with a normal small failure share.
  - Including `cache_hit` in the denominator: hides an outage behind cached repeats.
  - An SLO with a burn rate for descriptions: more than a sole-user site needs now; can come later if the description gets an SLO.
  - App Insights (log-based) alert on "overview failed": a second alerting path, and log alerts are billed per rule.
- **Blind spots:** a model that fails under half of the time; failures counted by a pod before its first scrape (with `minReplicas: 1` a pod normally runs before uploads arrive; in experiment 5 the faulty pod was scraped at 0 before its first failure); a hanging model (no result at all) shows as missing `ok`, not as `failed`, until the call times out; a burst of 3 or more undecodable or oversized images (`prepare_image` failures, which count as `failed`) with no successful description in the window can fire it without a model problem.
- **Untested:** the alert firing in Azure (design-verified from the promtool replay of the real samples). Evidence when it is next exercised: a re-run of experiment 5 or the next real outage, with the Fired/Resolved times from the alerts query.

## D-055 M8 runner VM: small VM, Entra sign-in, one-job runner, SSH door opened by hand — Accepted (owner, 2026-12-18, in chat: "You have my permission", answering the batch ask for the VM, disk and public IP, the Microsoft.DevTestLab registration, the VM login role, the per-session SSH rule, the `runner` environment and the required check, with Entra sign-in as recommended; orchestrator-reported)
- **Context:** D-044 fixed the runner's security rules and left the VM, its access, identity and registration to M8 start. The researcher re-checked prices and docs on 2026-12-18 (centralus retail prices, Microsoft Learn, GitHub docs).
- **Decision:**
  - **VM:** `vm-gyazo-runner-dev`, Standard_B2als_v2 (2 vCPU, 4 GiB, $0.0425/h; as accepted on 2026-12-18. The size actually used is in the addendum below: no Basv2 quota), Ubuntu 24.04 LTS, Trusted Launch (secure boot, vTPM), 32 GiB Standard SSD ($2.40/mo), in a new subnet `snet-runner` (10.20.9.0/27) with its own NSG. A Standard static public IP ($3.65/mo) is its way out to GitHub, because the VNet has no NAT and default outbound is off. A free DevTest auto-shutdown at 03:00 UTC backs up "off when not in use"; it needs the `Microsoft.DevTestLab` provider registered (NotRegistered on 2026-12-18; `Microsoft.Compute` is Registered), which is part of the same ask. About $6/mo while deallocated, about $37/mo if left on.
  - **The SSH door is not in Terraform.** The NSG has no inbound allow rule in code. The one rule (TCP 22 from the owner's /32) is added with `az network nsg rule create` while we work on the VM and removed afterwards; each is an owner-approved command. Why: the owner's home IP would otherwise sit in git or in the `tfplan` artifact, which any logged-in GitHub user can download from this public repo.
  - **Sign-in:** Entra ID login (`AADSSHLoginForLinux` extension, `az ssh vm` / `az ssh config` for Ansible), so no long-lived key is needed day to day. The owner gets "Virtual Machine Administrator Login" on that VM only, created in `infra/bootstrap` (the ci-apply ABAC condition only allows service-principal grants, like the other human grants). A break-glass public key is required by azurerm; the private key stays on the owner's PC.
  - **Identity:** the VM has a system-assigned identity (the login extension needs it) with **no role assignments**. The playbook blocks IMDS and WireServer for the runner user, so a job can't use it anyway.
  - **Runner:** a just-in-time runner per job. The operator mints the config with `gh api POST repos/<owner>/<repo>/actions/runners/generate-jitconfig` and passes it over stdin to a small script that exports it and starts `run.sh` in a transient systemd unit with `--setenv=NAME` (copied from the environment, not written in the argv; `ansible/playbooks/run-job.yml`, `no_log`). It's never written to persistent disk or put on a command line; it does sit in the transient unit file under `/run/systemd/transient` (0644, readable by local users: only the operators and the runner user the config is for) until the job ends, and `config.sh` and registration tokens are never used. GitHub removes the runner after one job.
  - **Ansible:** ansible-core 2.22.x from WSL2 or a container (no Windows control node). `site.yml` only converges (the M8 criterion: second run = 0 changes). `run-job.yml` starts a job; `reset.yml` wipes the runner user's home and re-converges (D-044).
  - **GitHub side:** `.github/workflows/runner.yml` (manual, main-only `if:`, environment `runner` with the owner as reviewer and a main-only branch policy). `scripts/check_selfhosted.py` runs in pr.yml as `self-hosted runner guard`: a job counts as a runner job unless every `runs-on` label is a GitHub-hosted image (an allowlist: labels are case-insensitive and the runner also answers to `linux`/`x64`). It fails if such a job's workflow has a pull_request, pull_request_target, workflow_run, workflow_call, non-main push or other trigger, or the job's `if:` isn't the main guard (alone or with `&&`; `||` and `!` are rejected), or it doesn't use the environment. `.github/CODEOWNERS` covers `.github/workflows/**` (documentation, D-044). Adopted as a required check (the 14th on `main`, owner-approved in the batch above): it always runs and takes seconds.
  - Everything is off by default (`runner_enabled`, `runner_login_enabled` = false), so merging the code creates nothing.
- **Alternatives:** B2ats_v2 ($13.8/mo on 24/7, 1 GiB: the login extension's minimum, too tight for a runner plus a job); SSH key + NSG rule (no IAM role or extension, but a long-lived key is the daily path); the IP in a GitHub secret (still lands in the downloadable plan artifact); Bastion (about $140/mo); a NAT gateway instead of the public IP (more cost, and SSH would still need a path); `az vm run-command` instead of SSH (on the ask list each time, and not how Ansible works).
- **Known gap:** a job can reach the rest of the VNet (including the AKS subnet) through the NSG's default allow-VirtualNetwork outbound rule; D-044 doesn't require more, and the real boundary is who can dispatch a job (D-044).
- **Untested until the live run:** the runner reading `ACTIONS_RUNNER_INPUT_JITCONFIG` (fallback: `--jitconfig`, which would put the config in the argv), that `terraform plan` shows no NSG change after the hand-made SSH rule exists, the second `site.yml` run reporting 0 changes, `ProtectSystem=strict` with real jobs, the `az ssh config` host alias, and how long an unused JIT config stays valid (no official figure found).

## D-055 addendum: D2als_v7 instead of B2als_v2 (2026-12-19)
- **What happened:** the first apply (run 50418913926) created the subnet, NSG, its association, the public IP and the NIC, then failed on the VM: the subscription's `standardBasv2Family` quota in centralus is 0. An automatic quota increase to 2 (`az quota create`, owner-approved in chat) was refused with `QuotaNotAvailableForResource`. The first fallback, Standard_B2s, is `NotAvailableForSubscription` in centralus (caught in review, before any apply).
- **Decision (owner, in chat 2026-12-19, after the cost was explained; orchestrator-reported):** Standard_D2als_v7 (2 vCPU, 4 GiB, not burstable, $0.0804/h Linux retail). About $59/mo of compute (about $65/mo with the disk and public IP) only if left on 24/7; it is deallocated when not in use, with the nightly auto-shutdown as backstop. Deallocated cost is unchanged (about $6/mo: public IP and disk). `StandardDalsv7Family` quota is 10 vCPUs (0 used), and the regional limit (10 vCPUs, 4 used by the AKS node) leaves room for a second AKS node (autoscale max 2) plus this VM: 4 + 4 + 2 = 10.
- **Size requirements (az vm list-skus centralus, 2026-12-19):** Dalsv7 supports only the NVMe disk controller and Gen2 images; the SKU reports `AcceleratedNetworkingEnabled: True`, and Microsoft Learn lists accelerated networking as required for the Dalsv7 series (design-verified, not tested without it). So the VM sets `disk_controller_type = "NVMe"` (the Canonical Ubuntu 24.04 `server` image supports SCSI and NVMe, Gen2, Trusted Launch) and the NIC sets `accelerated_networking_enabled = true` (free).
- **Lifetime:** the owner intends to delete the VM, its disk and the public IP once the M8 evidence and the portfolio write-ups are done. That deletion is asked for separately (ask list).

## D-056 M9 teardown procedure and order — Proposed
- **Context:** the stack is short-lived: kept for the write-ups, then removed (success criterion 7, spec M9). `apply.yml` runs a plain `terraform plan`, so it can never produce a destroy plan; `allow_destroy` only lets through a plan that already deletes things. CI's apply identity holds Contributor on `rg-gyazo-dev` only, and Microsoft Learn ("Recover or purge deleted Foundry resources") requires the purge right on a soft-deleted AI account at subscription scope. The provider purges the AI account (`purge_soft_delete_on_destroy = true` in `envs/dev/versions.tf`) and, by default, the Key Vault (purge protection off, 7-day retention) on destroy, which needs that right too. Bootstrap's state is local and holds the main root's state backend.
- **Decision:** tear down in this order, each step approved by the owner in the session ([`docs/runbooks/teardown.md`](runbooks/teardown.md)): (1) bootstrap apply with `openai_eval_grant_enabled=false` and `runner_login_enabled=false` (2 grants removed; D-043 orders the eval grant first); (1b, optional) remove the runner VM through CI (`runner_enabled = false`): the push run must fail the guard, then a manual `allow_destroy` run passes it; (2) local `plan -destroy` and `apply <plan>` of `envs/dev`, signed in as the owner, plan read first; (3) confirm or purge the soft-deleted AI account and Key Vault; (4) check `rg-gyazo-dev` is empty (App Insights' automatic smart-detection rule may remain); (5) bootstrap `plan -destroy` and apply last; (6) subscription-wide check with `az group list`, `az resource list`, the `list-deleted` commands and custom roles, then Cost Management the next day. Left in place, all free: `NetworkWatcherRG`, the manual budget (D-017), provider registrations.
- **Alternatives:** a full CI destroy (a PR removing every module, then a manual `allow_destroy` run): keeps a run record and tests the guard, but the purge would likely fail with CI's rights, so a manual purge follows anyway, and the PR empties `envs/dev`. Deleting the resource groups directly: no ordering, but leaves soft-deleted items and no plan to read. Not tearing down: ~$20 a month while switched off (README cost notes).
- **Why:** the owner's path holds the rights the purge needs, keeps a readable plan before each delete, and needs no change to `apply.yml` or CI's roles. Step 1b exercises the guard on a small, intended delete.
- **Status of claims:** design-verified from the workflow, the Terraform and Microsoft Learn; nothing has run. CI's purge failing is design-verified, not tested. The destroy guard's blocking path is still untested (M1 gap) until step 1b runs.

## D-057 How the owner's standing sign-off is read — Accepted (orchestrator, 2026-12-19; owner may object)
- **Context:** on 2026-12-19 the owner wrote in chat: "Moving forward, you have my sign off on anything that has been reviewed and with any of the recommended approaches, long as it has been reviewed." (orchestrator-reported). Read broadly, it could cover ask-list items.
- **Decision:** it covers milestone sign-offs and merges of reviewed work that follow the orchestrator's stated recommendation, after a fresh reviewer and, for sign-offs, the auditor. It does not cover anything on the CLAUDE.md ask list, including but not limited to: destroy or replace (including teardown, D-056), IAM and federated credentials, secrets and key rotation, new cost, security-posture changes, deleting data, environment or branch protection, required checks, `apply.yml` or its guard, the state backend, OIDC trust, any other `kubectl`, `helm` or `az` mutation outside the D-038 classes, changes to D-038, CLAUDE.md, hooks or `.claude/settings.json`, and retro proposals that edit those. It does not widen D-038 or D-050: a merge whose effect (an `apply.yml` run, an Argo CD sync, a helm change) is an ask-list action still needs its own yes. Each of those still needs a specific yes in the session. First used for the M-AI and M6b sign-offs (#136).
- **Alternatives:** read it as covering everything reviewed (conflicts with CLAUDE.md, where the ask list is binding per action in the current session); ignore it and ask for each sign-off (the owner said earlier in this project that work sat waiting on an approval for hours while they slept; orchestrator-reported).
- **Why:** it removes the waits the owner complained about without widening the irreversible or security-relevant actions, which the generic wording doesn't name.
