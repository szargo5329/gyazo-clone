# deploy/argocd: GitOps with Argo CD (M6)

> **Status: live since 2026-12-17 03:05 UTC.** Argo CD manages the app; evidence in D-050.
> Steps marked **[OWNER]** change the cluster or GitHub and need the owner's approval each
> time: D-050 records the approval for the first install and
> for routine merges that Argo CD then deploys.

## What GitOps is
Today someone runs `helm upgrade` to deploy: a **push**. With GitOps, a program inside the
cluster reads git every two to five minutes and makes the cluster match: a **pull**.

```
merge to main ──► Argo CD sees the new commit ──► renders deploy/helm/gyazo
                                                      │ differs from the cluster?
                                                      ▼
                       smoke test  ◄── pods healthy ◄── apply
```

- **Git is the record.** What runs is what `main` says. Rolling back is `git revert`.
- **CI needs no cluster access.** Nothing outside the cluster holds a credential for it.
- **Manual changes don't last.** Argo CD undoes them (**self-heal**).
- **The catch:** a merge is now a deploy, so the PR review is the last gate.

| Here | Closest AWS idea |
|---|---|
| Argo CD | CodePipeline + CodeDeploy, but pulling from inside the cluster. AWS also offers Argo CD as a managed EKS capability |
| `Application` (what to deploy, and where) | A CloudFormation stack with Git sync |
| `AppProject` (what an Application may touch) | A permissions boundary |
| Self-heal | CloudFormation drift detection that also repairs the drift |
| PostSync hook (smoke test) | CodeDeploy's `AfterAllowTestTraffic` hook |

## Files
| File | What it is |
|---|---|
| `namespace.yaml` | Namespace `argocd`: strict Pod Security, no incoming traffic by default |
| `rbac.yaml` | The only rights Argo CD gets outside its namespace: one Role in `gyazo` |
| `values.yaml` | Settings for the Argo CD Helm chart |
| `project.yaml` | AppProject: this repo, namespace `gyazo`, ten kinds of object |
| `application.yaml` | Application: keep `gyazo` equal to the chart on `main` |
| `monitoring.yaml` | Scrape of the controller's metrics for the failed-deploy alert, and the one policy that lets it in ("Alerts") |

**Pinned:** chart `argo-cd` 10.20.12 (Argo CD v3.6.6) from `https://argoproj.github.io/argo-helm`;
digest in the repo index on 2026-12-16 UTC:
`sha256:f97db3ace770f5e137a21fe0faaa4b5b849276991c4062c1e88ace8b6c147d22`.

## Does it fit on the node?
Measured with `kubectl describe node` on 2026-12-17 UTC, after the move to Helm (one
`Standard_D4s_v6`, one worker running).
The scheduler counts **requests**, not real use.

| CPU requests | Amount | Running total |
|---|---|---|
| Already requested | 2272m | 2272m |
| **Argo CD:** controller 100 + repo-server 50 + server 25 + redis 25 | **200m** | 2472m |
| Worker scale-out, 1 → 3 | 100m | 2572m |
| Extra pods during an app rollout: api 50 + worker 50 | 100m | 2672m |
| Smoke Job 25 + certificate solver 10 | 35m | 2707m |
| Argo CD upgrading itself: extra pods 100 + setup Job 10 | 110m | **2817m** |
| Node can give out | | 3860m |
| **Left in the worst case** | | **1043m** |

Memory: 4224 MiB of 11791 MiB requested; Argo CD adds 512 MiB. The sizes are estimates: compare
them with `kubectl top pod -n argocd` after a few days.

## What Argo CD may do
The chart's default lets Argo CD do anything in the whole cluster. This setup has **no
ClusterRoles**: the controller may write the ten kinds the chart renders, in `gyazo` only. It
can't read Secrets there, and can't delete anything except one Job, `smoke-postsync` (the
smoke test).

It is still a powerful account. Argo CD does what `main` says, so a merge to `main` can now:
- **run a pod with the api's, worker's or smoke test's Azure identity** (write access to Deployments);
- **loosen the network rules,** including the default deny (NetworkPolicies);
- **change how far the worker scales,** and use KEDA's Azure identity, which can read the
  queue (ScaledObjects and TriggerAuthentications).

CRDs are cluster-wide too, but the person installing creates those.

## The connection string
The App Insights connection string isn't in git, and Argo CD only sees git. This assumes
option A in `deploy/helm/README.md`: a ConfigMap made once by hand,
`appinsights-connection`, holding only that string. The other telemetry settings stay in git,
including the one that keeps logs (which contain image IDs) from being exported.

`application.yaml` sets three chart values that plain Helm leaves at their defaults:

| Chart value | What it does |
|---|---|
| `appInsights.connectionStringConfigMap: appinsights-connection` | Leaves the string out of the chart's ConfigMap; api and worker also load the named one. If it is missing, new pods don't start, so tracing can't stop silently |
| `smoke.postSyncHook: true` | Adds the smoke test as a Job that runs after every sync |
| `monitoring.edgePodMonitor: false` | Skips the gateway's PodMonitor, which lives in `envoy-gateway-system`, outside Argo CD's fence. The live one stays and is applied by hand from `deploy/manifests/monitoring/envoy-podmonitor.yaml` |

The live `appinsights` ConfigMap keeps its old copy of the string, because Argo CD doesn't remove a
key it didn't add. People who open the UI may see it there until someone removes it by hand
(**[OWNER]**).

Changing the string later doesn't restart the pods: run `kubectl -n gyazo rollout restart`
for api and worker yourself (**[OWNER]**).

## Before you start
1. The app is managed by Helm. **Done:** release `gyazo`, revision 1, 2026-12-17 02:46 UTC
   (`deploy/helm/README.md`, "Migration").
2. This folder and the chart values above are on `main`: Argo CD reads `main`, not your branch.
3. The cluster is running and nothing is Pending.

## Install
1. **[OWNER]** Namespace and rights:
   ```sh
   kubectl apply -f deploy/argocd/namespace.yaml -f deploy/argocd/rbac.yaml
   ```
2. **[OWNER]** Argo CD itself. This also adds three CRDs. It doesn't touch the app:
   ```sh
   helm install argocd argo-cd --repo https://argoproj.github.io/argo-helm --version 10.20.12 \
     -n argocd -f deploy/argocd/values.yaml
   kubectl -n argocd get pods      # four pods, all Ready
   ```
3. Check that the Role isn't too tight. Run this twice, a few minutes apart, and again after "Adopt
   the app", because Argo CD reads `gyazo` only once it has an Application:
   ```sh
   kubectl -n argocd logs statefulset/argocd-application-controller --since=5m | grep -ci forbidden
   ```
   A count that stays above 0 means repeated 403s: read those lines before going on.

## Adopt the app
Argo CD doesn't install a second copy. It finds objects with the same names and patches them.

1. **[OWNER]** Create the ConfigMap with the connection string (`$CS`: see `deploy/helm/README.md`):
   ```sh
   kubectl -n gyazo create configmap appinsights-connection \
     --from-literal="APPLICATIONINSIGHTS_CONNECTION_STRING=$CS"
   ```
2. **[OWNER]** Create the project, and the Application with auto-sync **off**, so you can look first:
   ```sh
   kubectl apply -f deploy/argocd/project.yaml
   sed 's/enabled: true/enabled: false/' deploy/argocd/application.yaml | kubectl apply -f -
   ```
3. **Look at the diff** in the UI ("Access" below). Stop if you see anything other than:
   - Argo CD's tracking annotation on every object;
   - on the api and worker pod templates: the extra ConfigMap under `envFrom`, and a new
     `checksum/appinsights` value;
   - a new Job, `smoke-postsync`: the smoke test hook;
   - on the first adoption only: an old `checkov.io/skip1` annotation goes away.
4. **[OWNER]** Switch auto-sync on. The api and worker pods restart once, then the smoke test runs:
   ```sh
   kubectl apply -f deploy/argocd/application.yaml
   kubectl -n argocd get application gyazo      # Synced, Healthy
   ```
5. **From now on** never run `helm upgrade`, `helm rollback` or `helm uninstall` on `gyazo`. Argo CD uses
   Helm only to render, so Helm's own record is out of date, but `helm uninstall` would still
   delete the running app.
6. **[OWNER]** Once it has proved itself, delete Helm's record (not the app):
   ```sh
   kubectl -n gyazo delete secret -l owner=helm,name=gyazo
   ```
   **That Secret still holds the connection string,** because it was typed in at `helm install`.
   Argo CD neither uses nor updates it, so if the string changes, the old one stays there until you
   delete it. Deleting it also removes `helm rollback` as a way back; `git revert` replaces it.

   Older copies also stay in ConfigMaps: `appinsights-<hash>` from kustomize, and `appinsights` (see
   "The connection string"). The pods load `appinsights-connection` last, so its value wins. The string is an identifier, not a
   password: App Insights accepts only Entra sign-in.

`project.yaml`, `application.yaml`, `rbac.yaml` and `monitoring.yaml` are applied by hand, also later. Argo CD doesn't
manage them, so a merge can't widen its own fence.

## Access
There is no public address. Anyone with cluster access can look:
```sh
kubectl -n argocd port-forward svc/argocd-server 8080:443
```
Open `https://localhost:8080`. The browser warns about the self-signed certificate.

There is no login and no admin password: every visitor is read-only. Changes go through git, or
`kubectl` for someone with cluster rights. Pod logs are blocked because ours contain image IDs,
which work as links.

## Alerts
A failed or stuck deploy now sends an alert to the action group (D-053). Two rules, group
`argocd` in `observability/rules/slo.yml`, both non-paging (`ticket`):

| Alert | Fires when | Clears |
|---|---|---|
| `ArgoCDSyncFailed` | a sync ended Failed or Error (timeout, failed smoke test, rejected object), within about 2 minutes | 15 minutes later |
| `ArgoCDAppNotHealthy` | for 20 minutes the app is not Synced, or Degraded/Missing, or its last sync failed | when a sync succeeds and the app is Synced and Healthy |

A failed smoke test counts once, after Argo CD's one retry. An object removed from git keeps the app
OutOfSync (prune is off), so it fires the second rule until someone deletes the object. Nothing fires
while the cluster is stopped.

**How the metrics get there:** the managed Prometheus collector (`ama-metrics` in `kube-system`)
scrapes the controller's port 8082 every 60 s and keeps two metrics (`monitoring.yaml`). The chart's
own policies used to allow the metrics ports from every namespace; `values.yaml` closes that, and
`monitoring.yaml` allows only the collector.

**Apply, in this order:**
1. Merge the PR. `apply.yml` creates the rule group `prg-gyazo-dev-argocd` (one new resource, no
   role change).
2. **[OWNER]** The scrape and its policy (needs the metrics add-on, which installs the PodMonitor CRD):
   ```sh
   kubectl apply -f deploy/argocd/monitoring.yaml
   ```
3. **[OWNER]** Argo CD's values. The render changes only the controller and repo-server
   NetworkPolicies; no pod restarts. Look first, then upgrade:
   ```sh
   helm template argocd argo-cd --repo https://argoproj.github.io/argo-helm --version 10.20.12 \
     -n argocd -f deploy/argocd/values.yaml | kubectl diff -n argocd -f -
   helm upgrade argocd argo-cd --repo https://argoproj.github.io/argo-helm --version 10.20.12 \
     -n argocd -f deploy/argocd/values.yaml
   ```
   Step 2 comes first so the collector's way in exists before the chart's wide one closes. The
   other order only delays the first scrape.
4. Check: after a few minutes, `argocd_app_info` returns one series in the Azure Monitor workspace
   (Prometheus explorer), and `kubectl -n argocd get podmonitor` lists `argocd-application-controller`.

**Deploy:** change an image digest in `deploy/helm/gyazo/values.yaml` in a PR and merge it. Later, CI
opens that PR itself (not built yet: it needs the owner's choice of token).

**Roll back:**
```sh
git revert <commit>      # then open a PR and merge it
```
Argo CD starts applying it within about five minutes (gaps of up to 261 s between its looks at git
were seen on 2026-12-17; the v3.6.6 source allows about 300 s). This doesn't undo data: stored images stay.

**Good to know:**
- **A failed smoke test doesn't roll back** (design-verified). The new version keeps running and the sync says
  Failed. Argo CD retries once, then waits for a new commit. **Self-heal is off until then.**
- **A pod that never gets Ready** takes no traffic, and the old pod keeps serving. The sync
  is stopped after 7 minutes, and only then can Argo CD deploy your fix. A sync stopped this way isn't
  retried: the one retry is for syncs that fail by themselves (design-verified). Any other merge
  while the bad version is on `main` starts another 7-minute wait.
- **Each deploy's smoke test uploads an image,** so it pays for one or more AI overviews.
- **Self-heal usually skips the smoke test, but not always** (first case verified live 2026-12-17,
  second case design-verified):
  - Same commit as the last sync: Argo CD repairs only the objects that differ, and such a partial
    sync skips hooks.
  - `main` has moved on since the last sync, even by a docs-only commit: the repair counts as a new
    deploy, so it is a full sync **with** the smoke test. After that, the first case applies again.
    So it can't loop: at most one test, plus one retry, per commit.
  - Source, v3.6.6: `autoSync` and `alreadyAttemptedSync` in `controller/appcontroller.go`;
    `WithOperationSettings` in `controller/sync.go`, which skips hooks when resources are listed.
- **Removing an object from git doesn't delete it** (prune is off). The Application shows OutOfSync
  until someone deletes the object: **[OWNER]**.

**Emergency: stop Argo CD from changing anything. [OWNER]**
```sh
kubectl -n argocd patch application gyazo --type merge \
  -p '{"spec":{"syncPolicy":{"automated":{"enabled":false}}}}'
```
Applying `application.yaml` switches it back on.

## Uninstall
The app keeps running throughout.
1. **[OWNER]** `kubectl -n argocd delete application gyazo`. The file sets no finalizer, so the app's
   objects stay. Don't use `argocd app delete`: it tries to delete them too.
2. **[OWNER]** `helm uninstall argocd -n argocd`, then
   `kubectl delete -f deploy/argocd/rbac.yaml -f deploy/argocd/namespace.yaml`
3. **[OWNER]** The CRDs stay on purpose. To remove them:
   `kubectl delete crd applications.argoproj.io applicationsets.argoproj.io appprojects.argoproj.io`

To go back to Helm, run the `helm install --take-ownership` command in `deploy/helm/README.md` ("Migration").

## Known gaps
- Argo CD's pods may connect out to anywhere; only incoming traffic is limited.
- Argo CD's images are pinned by tag (through the chart version), not by digest.
- The failed-deploy alerts ("Alerts") haven't fired for real yet. A controller restart less than
  15 minutes after one failure can hide the next from `ArgoCDSyncFailed`; `ArgoCDAppNotHealthy` still fires.
- Argo CD creates an AppProject called `default` that allows any repo and any namespace. Nothing here
  uses it, and `rbac.yaml` still limits what an Application in it could do.
- CI lints and scans the chart with its defaults only. The render diff on PRs (D-051) does use Argo
  CD's values. Nothing checks these files against the Argo CD schemas.

## What has been checked
- **Verified:** the Argo CD chart renders with `values.yaml`; `project.yaml` and `application.yaml`
  match the schemas in that chart; the app chart lints and renders with Argo CD's values; the kinds
  in the project, the Role and that render are the same.
- **Design-verified** (read in the v3.6.6 source or docs): running without ClusterRoles, the sync
  timeout, retries, hooks and self-heal behaviour.
- **Verified live (2026-12-17):** "Install" and "Adopt the app", steps 1 to 4.
- **Verified (experiment 4, 2026-12-17):** a deploy by merge, and a rollback by `git revert`. Details: `experiments/04-bad-deploy/results.md`.
- **Verified (2026-12-17):** self-heal undid a manual change in 0.68 s (experiment 4, section 9).
- **Verified (2026-12-18, locally):** the chart renders and lints with the new values, and only the two
  metrics rules change; `monitoring.yaml` matches the Kubernetes and PodMonitor schemas; the alert
  rules pass their promtool tests.
- **Design-verified:** the metric names and labels, and which phase a timeout or a failed hook ends in
  (v3.6.6 source, D-053).
- **Untested:** a failed smoke test, the emergency stop and "Uninstall"; the scrape and
  both alerts live.
