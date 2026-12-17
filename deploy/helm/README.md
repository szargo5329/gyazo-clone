# deploy/helm: the gyazo chart (M5)

> **Status: live since 2026-12-17.** The chart took over the running objects (see "Migration").
> **Still untested:** upgrade, rollback, undo, an install on a new cluster, and the shorter gap
> after an api pod delete.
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
doesn't touch stored images. Revision 1 is the oldest you can return to; to go back to
kustomize, see "Undo".

## Migration from kustomize, without recreating anything (done 2026-12-17)
**Result** (run by the orchestrator at `main` 5abd96f with Helm v4.3.2, owner-approved):
- **Before:** no drift, nothing Pending. Replicas: api 1, worker 1.
- **Install:** 02:46:50 UTC, revision 1 deployed, both rollouts finished, replicas unchanged.
- **Availability:** a probe from outside got 200 for 141 of 141 requests between 02:46 and
  02:47:52; the slowest took 0.20 s. That averages a bit over one request per second, so a gap
  of up to about a second could have been missed.
- **After:** the smoke Job passed all 13 checks, no errors in the api or worker logs, the KEDA
  ScaledObject is Ready.
- **Not done yet:** step 6. Three old ConfigMaps remain (two `appinsights-<hash>`, one
  `worker-ai-<hash>`).

The steps are kept as the record, and for repeating them after an undo.

The objects exist already, owned by nobody as far as Helm is concerned, so a plain
`helm install` refuses to touch them. `--take-ownership` skips that refusal: Helm writes its
name on each object (one label, two annotations) and from then on treats it as its own.

What happens to the objects (from the Helm v4.3.2 source):
- Existing objects are patched in place. None is deleted or recreated, because the names and
  selectors are the same.
- Two ConfigMaps are created. The old hash-suffixed ones stay until clean-up.
- The api and worker **pods** are replaced, in one rolling restart each.
- The worker's replica count doesn't change (as observed), because neither the old manifest nor
  the chart sets it. KEDA's autoscaler would correct it anyway.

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
   Repeat the diff for `deploy/manifests/keda`, `/monitoring` and `/smoke`. Then record the
   replica counts:
   ```sh
   kubectl -n gyazo get deploy,hpa
   ```
2. **Preview:** run the `helm template ... | kubectl diff -f -` command from "Upgrade". Expect
   only the `managed-by` label, two new ConfigMaps (`appinsights`, `worker-ai`, without the
   hash suffix), checksums, ephemeral-storage, the api's strategy, startup probe,
   preStop and grace period, and changed `checkov.io/skip*` annotations (one dropped on the api,
   worker and smoke objects, one reworded on the worker). Those are notes for the scanner and
   change nothing at run time. Stop on anything else.
3. **Adopt:**
   ```sh
   helm install gyazo deploy/helm/gyazo -n gyazo --take-ownership --server-side=false \
     --set-literal "appInsights.connectionString=$CS"
   kubectl -n gyazo rollout status deploy/api --timeout=180s
   kubectl -n gyazo rollout status deploy/worker --timeout=180s
   ```
4. **Check:** run `kubectl -n gyazo get deploy,hpa` again and compare the replica counts with
   step 1. Then `helm status gyazo -n gyazo` and a smoke run
   (`kubectl -n gyazo create job smoke-$(date +%s) --from=cronjob/smoke`).
5. **From now on** don't run `kubectl apply -k` on `deploy/appinsights`, `deploy/manifests` or
   its `keda`, `monitoring` and `smoke` folders: it would undo the chart's changes.
6. **Clean up later,** when the chart has proved itself. The old `appinsights-<hash>` and
   `worker-ai-<hash>` ConfigMaps are unused. List them:
   ```sh
   kubectl -n gyazo get configmap -o name | grep -E '/(appinsights|worker-ai)-'
   ```
   **Needs the owner's approval:** `kubectl -n gyazo delete <name>` for each one listed. Never
   delete `appinsights` or `worker-ai` without a suffix: the running pods use them. Undo still
   works afterwards, because `kubectl apply -k` creates the hashed ones again.

**Possible blip in step 3:** the pod being replaced was created without the preStop sleep,
so it can exit a moment before Envoy stops sending to it. The estimate was up to about a second
of errors, this one time. The probe saw none, but could have missed a gap under 0.9 s. Later restarts have the sleep.

**Never do these on adopted objects, because they delete the running app:**
- `helm uninstall gyazo`
- `--rollback-on-failure` on the first **install** (its "rollback" is an uninstall)

If step 3 fails, the objects stay. Fix the cause and run `helm upgrade`, or undo.

### Undo (back to kustomize)
**Untested.** The kustomize files stay as they were at the cutover. If the images have moved on
since, first copy the current digests and settings from `values.yaml` into them, or undo also
rolls the app back.
```sh
kubectl apply -k deploy/appinsights
kubectl apply -k deploy/manifests/keda
kubectl apply -k deploy/manifests/monitoring
kubectl apply -k deploy/manifests/smoke
```
The first command also recreates `appinsights-<hash>` and `worker-ai-<hash>` if they were
cleaned up. This is another rolling restart of the pods, not a recreate of the objects.

Then make Helm forget the release. **Needs the owner's approval, because it deletes:**
```sh
kubectl -n gyazo delete secret -l owner=helm,name=gyazo   # Helm's records only, not the app
```

What undo leaves behind, all harmless:
- **Fields only the chart sets:** ephemeral-storage, the api's strategy, preStop, startup probe
  and grace period, the checksums and Helm's two annotations. `kubectl apply` only removes
  fields it added itself.
- **The chart's ConfigMaps** `appinsights` and `worker-ai`, now unused. Deleting them also needs
  the owner's approval.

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
Argo CD renders the chart from git, so the value typed at install time isn't there and
rendering would fail. The owner needs to choose:

| Option | For | Against |
|---|---|---|
| **A. ConfigMap created once outside git** (recommended if the string must stay out of git) | Argo never sees the value | Small chart change (`envFrom` points at a ConfigMap the chart doesn't create); one manual step per cluster; changing it doesn't restart the pods |
| B. Parameter on the live Argo `Application` | No chart change | That Application no longer matches git |
| C. Commit the string | Simplest, everything in git | Reverses the rule in D-039. It is an identifier, not a credential, while App Insights accepts only Entra sign-in, but the repo is public |
