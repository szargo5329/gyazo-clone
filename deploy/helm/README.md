# deploy/helm: the gyazo chart (M5)

> **Status: untested on the cluster.** The chart renders, lints and passes schema and
> checkov checks. No install, upgrade, rollback or migration step below has been run yet.
> Every `helm install`, `upgrade` and `rollback` needs the owner's approval (D-038).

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

See exactly what it would create, without a cluster (any fake string works here):
```sh
helm template gyazo deploy/helm/gyazo -n gyazo \
  --set-literal appInsights.connectionString=InstrumentationKey=fake
```

## What is not in the chart
| Left out | Why | Applied with |
|---|---|---|
| Namespace `gyazo` | It must exist before the release, carries the Pod Security labels, and deleting it would delete everything in it, including the routes from `deploy/edge` | `deploy/manifests/namespace.yaml` |
| SecretProviderClasses `owner-api-key`, `smoke-owner-api-key` | The secrets hook only allows the two existing files, and only the owner changes the hook. Without them the api and smoke pods can't start | `deploy/manifests/secretproviderclass.yaml`, `deploy/manifests/smoke/secretproviderclass.yaml` |
| `deploy/edge`, `deploy/manifests/experiments` | Separate lifecycles | their own READMEs |

On a new cluster, apply those three files first. KEDA and the metrics add-on must be on, or
set `keda.enabled=false` and `monitoring.enabled=false`.

## The connection string
`appInsights.connectionString` is never committed. Rendering fails without it, so a deploy
can't silently stop trace export. Put it in a shell variable for the commands below:
```sh
CS=$(terraform -chdir=infra/terraform/envs/dev output -raw app_insights_connection_string)
```
Use `--set-literal`, because the string contains `;` and `=`. Helm stores it with the release, in
a Secret in the `gyazo` namespace.

## Install (new cluster only)
On the current cluster the objects already exist: use "Migration" instead.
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
doesn't touch stored images. Revision 1 is the oldest you can return to; to go back to
kustomize, see "Undo".

## Migration from kustomize, without recreating anything
The objects exist already, owned by nobody as far as Helm is concerned, so a plain
`helm install` refuses to touch them. `--take-ownership` (checked in Helm v4.3.2) makes Helm
adopt them in place: it adds its ownership label and annotations and patches the differences.
Names and selectors are the same, so nothing is deleted or recreated. The api and worker
each do one rolling restart.

`--server-side=false` matters. Helm 4 uses server-side apply by default, where Kubernetes
tracks which tool owns each field. `kubectl` still owns these fields, so Helm would hit
conflicts now and again at later upgrades. Client-side mode has no such conflicts, and later
upgrades keep the mode automatically.

1. **Before:** confirm the live state equals git, and nothing is Pending. Both commands
   should print nothing (the first needs the local connection string file, see
   `deploy/appinsights/kustomization.yaml`):
   ```sh
   kubectl diff -k deploy/appinsights
   kubectl get pods -A --field-selector=status.phase=Pending
   ```
   Repeat the diff for `deploy/manifests/keda`, `/monitoring` and `/smoke`.
2. **Preview:** run the `helm template ... | kubectl diff -f -` command from "Upgrade". Expect
   only the `managed-by` label, two new ConfigMaps (`appinsights`, `worker-ai`, without the
   hash suffix), checksums, ephemeral-storage, and the api's strategy, startup probe,
   preStop and grace period. Stop on anything else.
3. **Adopt:**
   ```sh
   helm install gyazo deploy/helm/gyazo -n gyazo --take-ownership --server-side=false \
     --set-literal "appInsights.connectionString=$CS"
   kubectl -n gyazo rollout status deploy/api --timeout=180s
   kubectl -n gyazo rollout status deploy/worker --timeout=180s
   ```
4. **Check:** `helm status gyazo -n gyazo`, then a smoke run
   (`kubectl -n gyazo create job smoke-$(date +%s) --from=cronjob/smoke`).
5. **From now on** don't run `kubectl apply -k` on `deploy/appinsights`, `deploy/manifests` or
   its `keda`, `monitoring` and `smoke` folders: it would undo the chart's changes.
6. **Later,** once a rollback is no longer wanted, delete the old hash-suffixed ConfigMaps
   (a deletion, so ask the owner).

**Possible blip in step 3:** the pod being replaced was created without the preStop sleep,
so it can still exit a moment before Envoy stops sending to it. Expect up to about a
second of errors this one time. Later restarts have the sleep.

**Never do these on adopted objects, because they delete the running app:**
- `helm uninstall gyazo`
- `--rollback-on-failure` on the first **install** (its "rollback" is an uninstall)

If step 3 fails, the objects stay. Fix the cause and run `helm upgrade`, or undo.

### Undo (back to kustomize)
```sh
kubectl apply -k deploy/appinsights
kubectl apply -k deploy/manifests/keda
kubectl apply -k deploy/manifests/monitoring
kubectl apply -k deploy/manifests/smoke
kubectl -n gyazo delete secret -l owner=helm,name=gyazo   # Helm's records only: Helm forgets the release
```
This is another rolling restart, not a recreate. Fields that only the chart sets
(ephemeral-storage, preStop, startup probe, Helm's annotations) stay on the live objects,
because `kubectl apply` only removes fields it added itself. They are harmless.

## Restarts of the api
Experiment 1 measured about 2.5 s of errors when the only api pod was deleted: it exited
about 1 s after the delete, before its replacement was listening. The chart changes two things:
- **preStop sleep, 15 s:** the old pod keeps serving while the new one starts.
- **startup probe, every 1 s:** the new pod is Ready soon after it starts listening, not at the
  next 10 s readiness check.

During an **upgrade** the new pod must be Ready before the old one stops (`maxUnavailable: 0`),
so no gap is expected. After a **pod delete** a shorter, partial gap is still likely: with no
Ready pod, Envoy spreads requests over both pods, including the new one before it listens.
Closing that needs a retry policy in `deploy/edge` or a second replica. Re-run experiment 1a
to measure both.

## Argo CD (M6)
Argo CD renders the chart from git, so the value typed at install time isn't there and
rendering would fail. The owner needs to choose:

| Option | For | Against |
|---|---|---|
| **A. ConfigMap created once outside git** (recommended if the string must stay out of git) | Argo never sees the value | Small chart change (`envFrom` points at a ConfigMap the chart doesn't create); one manual step per cluster; changing it doesn't restart the pods |
| B. Parameter on the live Argo `Application` | No chart change | That Application no longer matches git |
| C. Commit the string | Simplest, everything in git | Reverses the rule in D-039. It is an identifier, not a credential, while App Insights accepts only Entra sign-in, but the repo is public |
