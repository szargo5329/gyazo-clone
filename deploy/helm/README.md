# deploy/helm: the gyazo chart (M5)

> **Status: live since 2026-12-17.** The chart took over the running objects (see "Migration").
> **Still untested:** `helm upgrade` and `helm rollback` (Argo CD replaced both), an install on a
> new cluster, and the shorter gap after an api pod delete.
> Every `helm install`, `upgrade` and `rollback` needs the owner's approval: the standing
> approval D-038 doesn't cover Helm.

A **chart** is a folder of Kubernetes YAML with blanks (`templates/`) plus the values that
fill them (`values.yaml`). Installing it creates a **release**: Helm remembers which
objects it created and keeps each past version, so it can upgrade and roll back.
(Closest AWS idea: a CloudFormation template, its parameters and the stack.)

| File | What it is |
|---|---|
| `gyazo/values.yaml` | Every setting: image digests, identities, sizes. Start here |
| `gyazo/values.schema.json` | Rejects a malformed image digest or connection string |
| `gyazo/templates/_helpers.tpl` | Snippets shared by the templates (labels, security settings) |
| `gyazo/templates/*.yaml` | The objects: api, worker, service accounts, network policies, two ConfigMaps, KEDA, PodMonitors, smoke test |

Two things you will see in every template:
- `{{ include "gyazo.labels" . }}` pastes in a snippet from `_helpers.tpl`. The dot hands the
  snippet all the values.
- `nindent 4` puts pasted text on a new line, indented 4 spaces. YAML needs the right indent.

See exactly what it would create, without a cluster (any fake string works here):
```sh
helm template gyazo deploy/helm/gyazo -n gyazo \
  --set-literal appInsights.connectionString=InstrumentationKey=fake
```

## What is not in the chart
| Left out | Why | Applied with |
|---|---|---|
| Namespace `gyazo` | It must exist before the release, carries the Pod Security labels, and deleting it would delete everything in it, including the routes from `deploy/edge` | `deploy/manifests/namespace.yaml` |
| SecretProviderClasses `owner-api-key`, `smoke-owner-api-key` | They decide which identity reads the owner key, so they change on their own, with the owner's approval (D-049). Without them the api and smoke pods can't start | `deploy/manifests/secretproviderclass.yaml`, `deploy/manifests/smoke/secretproviderclass.yaml` |
| The gateway's PodMonitor, under Argo CD only (`monitoring.edgePodMonitor: false`) | It lives in `envoy-gateway-system`, which Argo CD can't touch | `deploy/manifests/monitoring/envoy-podmonitor.yaml` |
| `deploy/edge`, `deploy/manifests/experiments` | Separate lifecycles | their own READMEs |

On a new cluster, apply the namespace and the two SecretProviderClasses first. KEDA and the metrics add-on must be on, or
set `keda.enabled=false` and `monitoring.enabled=false`.

## The connection string
`appInsights.connectionString` is never committed. Rendering fails without it, so a deploy
can't silently stop trace export. Put it in a shell variable for the commands below:
```sh
CS=$(terraform -chdir=infra/terraform/envs/dev output -raw app_insights_connection_string)
```
Use `--set-literal`, because the string contains `;` and `=`. Helm stores it with the release, in
a Secret in the `gyazo` namespace. It also shows up in `helm get values`, `helm get manifest`
and possibly your shell history, so don't paste those anywhere public.

## Install (new cluster only)
The current cluster already has the release: use "Upgrade".
```sh
helm install gyazo deploy/helm/gyazo -n gyazo --set-literal "appInsights.connectionString=$CS"
kubectl -n gyazo rollout status deploy/api --timeout=180s
kubectl -n gyazo rollout status deploy/worker --timeout=180s
```

## Upgrade
Edit `values.yaml` (for example an image digest), merge the PR, then from a clean `main`:
```sh
helm template gyazo deploy/helm/gyazo -n gyazo \
  --set-literal "appInsights.connectionString=$CS" | kubectl diff -f -   # exit code 1 = there are changes
helm upgrade gyazo deploy/helm/gyazo -n gyazo --reset-then-reuse-values
kubectl -n gyazo rollout status deploy/api --timeout=180s
```
`--reset-then-reuse-values` takes the new `values.yaml` and adds back what was passed on the
command line before (the connection string). Don't use `--reuse-values`: it keeps the **old**
`values.yaml`, so a new image digest would be ignored.

Changing a ConfigMap value also restarts the pods that read it, because each pod template
carries a hash of its ConfigMaps (`checksum/...`).

## Rollback
```sh
helm history gyazo -n gyazo
helm rollback gyazo <revision> -n gyazo
```
This restores every object in the chart, including ConfigMaps, as a new revision. It
doesn't touch stored images. Revision 1 is the oldest you can return to.

## Migration from kustomize, without recreating anything (done 2026-12-17)
**Result** (run by the orchestrator at `main` 5abd96f with Helm v4.3.2, owner-approved):
- **Before:** no drift, nothing Pending. Replicas: api 1, worker 1.
- **Install:** 02:46:50 UTC, revision 1 deployed, both rollouts finished, replicas unchanged.
- **Availability:** a probe from outside got 200 for 141 of 141 requests between 02:46 and
  02:47:52; the slowest took 0.20 s. That is about 2 requests per second, at most
  0.9 s apart, so a shorter gap could have been missed.
- **After:** the smoke Job passed all 15 checks, no errors in the api or worker logs, the KEDA
  ScaledObject is Ready.
- **Not done yet:** the clean-up below. Three old ConfigMaps remain (two `appinsights-<hash>`, one
  `worker-ai-<hash>`).

**How it worked.** The objects already existed, so a plain `helm install` refused to touch them.
`--take-ownership` skips that refusal: Helm writes its name on each object and patches it in
place. Nothing is deleted or recreated, because names and selectors are the same; the api and
worker pods restart once. `--server-side=false` avoids conflicts with `kubectl`, which still owns
the fields. The command (also the way back to Helm from Argo CD, `deploy/argocd/README.md`):
```sh
helm install gyazo deploy/helm/gyazo -n gyazo --take-ownership --server-side=false \
  --set-literal "appInsights.connectionString=$CS"
kubectl -n gyazo rollout status deploy/api --timeout=180s
kubectl -n gyazo rollout status deploy/worker --timeout=180s
```
The full steps (checks before and after), and the kustomize files they started from, are in git history:
[this README at `34c2e2c`](https://github.com/szargo5329/gyazo-clone/blob/34c2e2c/deploy/helm/README.md#migration-from-kustomize-without-recreating-anything-done-2026-12-17).

**There is no way back to kustomize any more.** Roll back with `git revert`
(experiment 4, `experiments/04-bad-deploy/`).

**Clean up the old ConfigMaps.** Nothing uses `appinsights-<hash>` and `worker-ai-<hash>`. List them:
```sh
kubectl -n gyazo get configmap -o name | grep -E '/(appinsights|worker-ai)-' | grep -v appinsights-connection
```
**Needs the owner's approval:** `kubectl -n gyazo delete <name>` for each one listed. Never delete
`appinsights`, `worker-ai` or `appinsights-connection`: the running pods use them.

**Never do these, because they delete the running app:**
- `helm uninstall gyazo`
- `--rollback-on-failure` on the first **install** (its "rollback" is an uninstall)

## Restarts of the api
Experiment 1 measured about 2.5 s of errors when the only api pod was deleted: it exited
about 1 s after the delete, before its replacement was listening. The chart changes two things:
- **preStop sleep, 15 s:** the old pod keeps serving while the new one starts.
- **startup probe, every 1 s:** once it passes, the kubelet should run the readiness check at
  once instead of at the next 10 s tick. This is **design-verified** only (read in the kubelet
  v1.36 source); the time to Ready has not been measured.

During an **upgrade** the new pod must be Ready before the old one stops (`maxUnavailable: 0`),
so no gap is expected. After a **pod delete** a shorter, partial gap is still likely: with no
Ready pod, Envoy spreads requests over both pods, including the new one before it listens.
Closing that needs a retry policy in `deploy/edge` or a second replica. A re-run of
experiment 1a measures the new gap and the time to Ready.

## Argo CD (M6)
Argo CD renders this chart from git, where the connection string isn't.
`appInsights.connectionStringConfigMap` names a ConfigMap made once by hand that holds it. When
set, `connectionString` is ignored, and new pods don't start if that ConfigMap is missing.
`smoke.postSyncHook` and `monitoring.edgePodMonitor` are also there for Argo CD; leave all three
at their defaults when you use Helm directly.

Once Argo CD manages the app, don't run `helm upgrade`, `rollback` or `uninstall`. Steps:
`deploy/argocd/README.md`. Decision: D-050.
