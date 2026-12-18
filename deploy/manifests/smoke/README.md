# deploy/manifests/smoke: in-cluster post-deploy smoke test (D-030)

> The Helm chart owns the smoke CronJob, service account and NetworkPolicy
> (`deploy/helm/gyazo/templates/smoke.yaml`), and the image digest is in its `values.yaml`. Only
> `secretproviderclass.yaml` is applied from this folder, by hand, with the owner's approval.
> Argo CD also runs this test after every sync (Job `smoke-postsync`).

Runs `scripts/smoke.py` as a Kubernetes Job inside the cluster, against the public URL.
The owner API key is read from Key Vault by the Secrets Store CSI driver and mounted as a
file (`OWNER_API_KEY_FILE`), so in the normal workflow it never leaves Azure and no human or
agent handles it. (A cluster admin can still mount it by running a pod as service account
`smoke` or `api`; see D-030.) The only output is the PASS/FAIL lines in the pod log;
`smoke.py` never prints the key.

| Object | What it is |
|---|---|
| Service account `smoke` | Federated to `id-gyazo-smoke-<env>` (only role: Key Vault Secrets User on the env vault) |
| CronJob `smoke` | Suspended, used only as a Job template (never scheduled) |
| NetworkPolicy `smoke` | No ingress; egress DNS, the gateway's Envoy proxy pods on 10443, TCP 443 to outside the cluster |
| SecretProviderClass `smoke-owner-api-key` (`secretproviderclass.yaml` here) | Key Vault object `owner-api-key`, file mount only (no `secretObjects`, so no Kubernetes Secret), read as the smoke identity |

## First run (2026-11-28)
Job `smoke-20261128194033`, after the first apply (then still plain manifests):
- **Verified:** the CSI driver mounted `owner-api-key` as `id-gyazo-smoke-dev` and
  `load_key()` read it, with no workload-identity webhook label (the fallback below was not
  needed).
- **Verified:** the pod reached the gateway's Envoy proxy through NetworkPolicy `smoke`
  (reached Envoy and received its staging certificate; verification failed as expected).
- **Expected failure:** `httpx.ConnectError` with `CERTIFICATE_VERIFY_FAILED`: the
  certificate was still from Let's Encrypt staging, whose CA isn't trusted.
- **Untested:** the full 15-check run (waits for the production certificate) and which
  network path the traffic took (no request reached the api, so there was no log line to
  read; see "Evidence that settles the path").

## SecretProviderClass
The CronJob mounts SecretProviderClass `smoke-owner-api-key`: the same Key Vault object as
`owner-api-key` in `../secretproviderclass.yaml`, but with `clientID` = the smoke identity.
It names the secret and never holds a value; the owner allowlisted this exact path in the
`block_secrets` hook (no rename to slip past it, see D-027). Its `clientID` is the smoke
identity's client ID, the same value as `identity.smoke.clientId` in the chart's `values.yaml`
(prerequisite 2).

## Prerequisites (in order)
1. **Terraform** (CI apply, owner approves the gate): creates `id-gyazo-smoke-<env>`, its
   federated credential and the Key Vault Secrets User assignment. **Done:** CI apply run
   46189147028 ("Apply complete! Resources: 3 added").
2. **Client ID:** `identity.smoke.clientId` in the chart's `values.yaml` and the
   SecretProviderClass `clientID` =
   `terraform -chdir=infra/terraform/envs/dev output -raw smoke_identity_client_id`.
   **Done:** `d8b07c69-354e-4bb1-ba5e-a6d8fafd2176` (`az identity show` on
   `id-gyazo-smoke-dev`).
3. **Image:** the `gyazo-smoke` digest from the push job summary, set as `images.smoke.digest` in
   the chart's `values.yaml`. Keep `../experiments/kustomization.yaml` equal to it.
4. `secretproviderclass.yaml` here, the chart and `deploy/edge` applied, and the **production**
   Let's Encrypt certificate in place: `smoke.py` verifies TLS, so a staging certificate fails
   every request (observed on the first run).
5. Your IP is in the API server's authorized ranges (D-021).

## Run and read the result
```sh
name=smoke-$(date +%s)
kubectl -n gyazo create job "$name" --from=cronjob/smoke
# Wait until the Job has finished either way (activeDeadlineSeconds caps it at 5 minutes).
until kubectl -n gyazo get job "$name" -o jsonpath='{.status.conditions[*].type}' | grep -Eq 'Complete|Failed'; do sleep 5; done
kubectl -n gyazo logs job/"$name"                         # PASS/FAIL lines, "All checks passed."
kubectl -n gyazo get job "$name" -o jsonpath='{.status.succeeded}{"\n"}'   # 1 = passed
```
The Job and its pod are deleted an hour after they finish (`ttlSecondsAfterFinished`).
Jobs created with `--from=cronjob/smoke` are owned by the CronJob, so its history limits
(3 succeeded, 3 failed) may prune older finished runs sooner.
Each run makes 4 `POST /upload` requests. The gateway's rate limit is 10/minute per source
IP, so don't start more than two runs within a minute.

## What this tests, and what it doesn't
The pod calls `https://gyazo-dev-px0x8.centralus.cloudapp.azure.com`. That name resolves (via
CoreDNS and Azure DNS) to `pip-gyazo-dev`, the external IP of the Envoy LoadBalancer Service.

**Expected path (design-verified, not yet observed):** traffic to that IP never reaches the
Azure load balancer. This cluster runs Cilium with kube-proxy replacement
(`kube-proxy-replacement: true` in `kube-system/cilium-config`, read 2026-11-28; socket-level
load balancing is host-namespace only, so pod traffic is translated per packet by BPF on
the pod's interface). Cilium treats a LoadBalancer Service's external IP as a Service
frontend and translates it to an Envoy proxy pod on the same node, the same way kube-proxy
short-circuits in-cluster traffic to LoadBalancer IPs. cloud-provider-azure doesn't set
`ipMode: Proxy` on the Service status, which is what would opt out of this. For in-cluster
clients, `externalTrafficPolicy: Local` doesn't apply (that policy is for external traffic).
That's why the network policy allows the proxy pods on container port 10443: policy is
checked after the translation.

So a passing run proves: DNS, the TLS certificate and listener, Envoy routes, the body limit
and rate-limit filters (in the request path), the api, the owner key from Key Vault (as the
smoke identity), the worker, Blob storage and the user-delegation SAS over the internet.

It does **not** prove: the Azure LB rule on `pip-gyazo-dev`, the node NSG, health probes for
`externalTrafficPolicy: Local`, or client source-IP preservation. Those are only exercised by
traffic from outside the cluster, so the external checks in `deploy/edge/README.md`
(`curl` from your machine) stay part of every edge change.

**Evidence that settles the path** (first run):
- `kubectl -n gyazo get pod -l app.kubernetes.io/name=gyazo-smoke -o wide` (smoke pod IP), then
  `kubectl -n gyazo logs deploy/api --tail=20`: the upload requests show a client IP.
  - Smoke pod IP (10.244.x.x): short-circuited inside the cluster, as expected.
  - The AKS outbound public IP: traffic went out through SNAT and came back through the
    Azure LB (hairpin). Record it in D-030; the 10443 policy rule is then unused.
- If the run fails on the very first request with a connect timeout while DNS works, suspect
  the network path, not the app:
  - The smoke network policy (the translated destination isn't matched, e.g. a different
    container port after an Envoy Gateway upgrade).
  - Any NetworkPolicy added later in `envoy-gateway-system` (none today, a D-028 known gap):
    it must admit the smoke pods on 10443.
  - With more than one node: Cilium may apply `externalTrafficPolicy: Local` to in-cluster
    traffic to the LoadBalancer IP too, and pick only node-local backends. A smoke pod on a
    node without an Envoy proxy pod would then get no backend. Check where the pods run
    (`kubectl get pod -o wide` in both namespaces). Since 2026-11-28 the system pool runs
    two nodes (the autoscaler added one for the Envoy proxy pod), so this can now happen.

## If the CSI mount fails (first-run fallback)
The pod has no `azure.workload.identity/use` label, on the basis that the CSI driver uses the
kubelet-issued service account token (CSIDriver `tokenRequests`). If the pod stays in
`ContainerCreating` and `kubectl -n gyazo describe pod` shows an auth error from the Azure
provider (e.g. a token or federated-credential error, not "SecretProviderClass not found"):
add `azure.workload.identity/use: "true"` to the pod template labels in the chart's `smoke.yaml`
(PR, review), and record in D-030 that it was needed. Trade-off: the webhook then also injects a
federated token into the smoke container, so a compromised smoke process could act as
`id-gyazo-smoke-<env>` (read Key Vault secrets) for the life of the pod.

## Remove
Set `smoke.enabled=false` in the chart's values. Argo CD doesn't delete objects (`prune: false`), so
the live ones then need deleting by hand, with the owner's approval. The identity stays in Terraform.
