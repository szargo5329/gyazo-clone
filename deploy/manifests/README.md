# deploy/manifests: what the Helm chart leaves out

The app itself is in [`deploy/helm`](../helm/README.md), and Argo CD deploys it. This folder
holds the few objects the chart doesn't manage, plus the load generator for experiments.

| File | What it is | Apply it |
|---|---|---|
| `namespace.yaml` | Namespace `gyazo` with Pod Security `restricted` | Before everything else on a new cluster |
| `secretproviderclass.yaml` | SecretProviderClass `owner-api-key`: the api reads the owner key from Key Vault as a file. Names the secret, holds no value | **[OWNER]** It decides which identity reads the key |
| `smoke/secretproviderclass.yaml` | The same for the smoke test, as the smoke identity. Also used by the experiments. How the smoke test works: `smoke/README.md` | **[OWNER]** Same reason |
| `monitoring/envoy-podmonitor.yaml` | Scrapes the public gateway's metrics for the availability SLO (D-039). In `envoy-gateway-system`, which Argo CD can't touch, so the Application switches it off in the chart | By hand, after `deploy/edge` and with the metrics add-on on |
| `experiments/` | Load generator (D-035). Only during an experiment | `kubectl apply -k deploy/manifests/experiments` |

Everything except `experiments/` is applied one file at a time:
```sh
kubectl diff -f deploy/manifests/namespace.yaml     # no output = the cluster already matches
kubectl apply -f deploy/manifests/namespace.yaml
```
Don't use `-R` on this folder: it would also install the experiments.

The api and smoke pods don't start until the owner key is in Key Vault
(`docs/runbooks/owner-key.md`) and their SecretProviderClass exists.

## Where the old files went
Until 2026-12-17 the whole app was plain manifests here, with an overlay in `deploy/appinsights`.
They were kept for a while as a way back and removed once a rollback by `git revert` had worked
(experiment 4). The last commit that has them is
[`34c2e2c`](https://github.com/szargo5329/gyazo-clone/tree/34c2e2c/deploy/manifests). Don't apply
them: they would undo the chart's settings and bring back old images.
