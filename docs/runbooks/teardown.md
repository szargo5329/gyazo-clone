# Runbook: tear everything down (M9, success criterion 7)

Decision and reasons: [D-056](../decisions.md). **Every step below deletes something. Each
one needs the owner's yes in the session where it runs** (CLAUDE.md ask list); none is
covered by D-038.

Why not just CI: `apply.yml` runs a plain `terraform plan`, so it never produces a destroy
plan, and its `allow_destroy` input only lets through a plan that already deletes things.
CI's apply identity also holds Contributor on `rg-gyazo-dev` only, and purging a
soft-deleted AI account needs that right at subscription scope (Microsoft Learn,
"Recover or purge deleted Foundry resources"). So the main destroy runs locally, signed in
as the owner, from a plan that is read before it is applied. `terraform destroy` itself is
blocked in this repo's permissions; `plan -destroy` then `apply <plan>` is used instead.
The deny list also matches `terraform * -destroy`, so **the owner runs the two `plan -destroy`
commands (steps 2 and 5) in their own terminal**. The orchestrator then reads the saved plan
with `terraform show <plan>` and summarises it, and the owner approves the `apply <plan>` prompt.

The destroy guard (D-016) can be tested on the way, by removing only the runner VM through
CI first (step 1b, optional).

## Pre-check, 2026-12-20 (nothing deleted)

| Check | Result | Label |
|---|---|---|
| What exists | 48 resources in 5 resource groups: `rg-gyazo-dev` (32 resources, plus the runner's OS disk, which Azure lists under the group name in capitals), `rg-gyazo-platform` (6), the AKS group `MC_*` (6 across two casings), the Azure Monitor group `MA_*` (2), `NetworkWatcherRG` (1). Each is named in step 2, goes with something named there (the runner's shutdown schedule and NIC, the Prometheus collection endpoint), is Azure-made and goes with its parent group (`MC_*`, `MA_*`), is a step 4 leftover (Failure Anomalies rule, Smart Detection action group), or is the free `NetworkWatcherRG` step 6 expects | verified (`az resource list`, names and types only) |
| Step 1 plan | `Plan: 0 to add, 0 to change, 2 to destroy`: `ci_eval_openai_user` and `human_runner_vm_admin_login`, as expected. The plan file was deleted unapplied | verified (local `terraform plan`, no apply) |
| Files steps 1, 2 and 5 need | `infra/bootstrap/terraform.tfstate` and `envs/dev/backend.hcl` exist locally and are git-ignored | verified (`ls`, `git check-ignore`; neither file read) |
| Runner OS disk | Deleted with the VM: the provider's `delete_os_disk_on_deletion` default is true, and `envs/dev/versions.tf` doesn't override it. Step 4 would show it if not | design-verified |
| Portal-added alert email receiver | Goes with `ag-gyazo-dev` in step 2 | design-verified |

## 0. Before starting

- Take every screenshot, export and recording you want: the site, the Azure Monitor (Grafana) dashboard,
  the Argo CD UI, an App Insights trace, the demo video. Deletion is permanent: AKS, its disks and
  every uploaded image can't be restored.
- Note the date for the Cost Management check afterwards.
- `infra/bootstrap/terraform.tfstate` (local state) must exist on this machine. If it is
  lost, step 5 becomes a manual delete of `rg-gyazo-dev` and `rg-gyazo-platform`.
- The cluster can stay Stopped: a stopped AKS cluster can be deleted.
- Nothing in the cluster needs removing first. Argo CD, the Helm release, Envoy Gateway and
  the hand-made `appinsights-connection` ConfigMap go with the cluster.

## 1. Bootstrap: remove the grants on resources about to go

```bash
terraform -chdir=infra/bootstrap plan -var=openai_eval_grant_enabled=false -var=runner_login_enabled=false -out=pre.tfplan
terraform -chdir=infra/bootstrap show pre.tfplan     # expect exactly 2 destroys: ci_eval_openai_user, human_runner_vm_admin_login
terraform -chdir=infra/bootstrap apply pre.tfplan
```

D-043 asks for the eval grant to go before the AI account.

## 1b. Optional: test the destroy guard with the runner VM

A PR that sets `runner_enabled = false` in `envs/dev/terraform.tfvars`. After the merge the
push-triggered apply must **fail at the guard** (it plans the VM, its disk, NIC, public IP, NSG and subnet as deletes). Then a manual run,
`gh workflow run apply.yml -f allow_destroy=true`, passes the guard and waits at the
`apply` gate; the owner approves it. Record both run IDs. This closes the M1 gap "the guard's
blocking path never ran live". Step 2's plan then no longer lists the runner resources.

## 2. Main root: destroy

```bash
cp infra/terraform/envs/dev/backend.hcl.example infra/terraform/envs/dev/backend.hcl   # fill in; never commit
terraform -chdir=infra/terraform/envs/dev init -backend-config=backend.hcl
terraform -chdir=infra/terraform/envs/dev plan -destroy -out=destroy.tfplan
terraform -chdir=infra/terraform/envs/dev show destroy.tfplan    # read it: only gyazo resources, nothing in bootstrap
terraform -chdir=infra/terraform/envs/dev apply destroy.tfplan
```

This removes AKS (its `MC_*` group goes with it), the Azure Monitor workspace (its `MA_*`
group goes with it), the collection rules, dashboards, alert rules, App Insights, Log
Analytics, the Logic App, Key Vault, ACR, storage, the AI account, the runner VM and its
network, the VNet, the public IPs, and every role assignment and identity the main root
made. A public IP or subnet can report "in use" for a minute while the cluster's load
balancer goes away: wait and re-run the plan. After any failed apply, run
`terraform state list` and plan again before retrying.

## 3. Purge what Azure keeps soft-deleted

The provider tries to purge the AI account and the Key Vault itself. Check, and purge by
hand if anything is listed (names from the list output):

```bash
az cognitiveservices account list-deleted -o table
az cognitiveservices account purge --location centralus --resource-group rg-gyazo-dev --name <name>
az keyvault list-deleted -o table
az keyvault purge --name <name> --location centralus
az monitor log-analytics workspace list-deleted-workspaces -o table   # not billed; holds the name 14 days
```

## 4. Check `rg-gyazo-dev` is empty

```bash
az resource list -g rg-gyazo-dev --query "[].{name:name,type:type}" -o table
```

The likely leftover is the "Failure Anomalies" smart-detection alert rule that App Insights
creates by itself, and its action group. Delete those by hand. Bootstrap refuses to delete a
resource group that still holds resources, which is the safety net here.

## 5. Bootstrap: destroy last

```bash
terraform -chdir=infra/bootstrap plan -destroy -out=boot-destroy.tfplan
terraform -chdir=infra/bootstrap show boot-destroy.tfplan
terraform -chdir=infra/bootstrap apply boot-destroy.tfplan
```

Removes `rg-gyazo-platform`, `rg-gyazo-dev`, the state storage account (and the main
root's state with it), the CI identities and their federated credentials, the custom roles
and the human grants. A custom role can fail with "role has assignments" for a few minutes
after its assignments go: wait and re-run.

## 6. Prove nothing billable remains

Don't print resource IDs (they contain the subscription ID).

```bash
az group list --query "[].name" -o tsv
az resource list --query "[].{name:name,type:type,rg:resourceGroup}" -o table
az cognitiveservices account list-deleted -o table
az keyvault list-deleted -o table
az role definition list --custom-role-only true --query "[].roleName" -o tsv
```

Expected: only `NetworkWatcherRG` with `NetworkWatcher_centralus` (created by Azure with the
VNet, free). Anything else: investigate. The next day, check Cost Management shows no new
charges. Save the outputs as the teardown evidence.

## 7. Outside Azure (free, tidy-up)

- The manual $50 budget (D-017) survives and is free; keep it or delete it in the portal.
- Remove the offline self-hosted runner registration.
- Remove the repo and environment variables the workflows read (`grep -rhoE 'vars\.[A-Z_]+'
  .github/workflows | sort -u`): today `AZURE_CLIENT_ID` (repo and the `plan`/`apply`
  environments), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_EVAL_CLIENT_ID`,
  `ACR_NAME`, `TFSTATE_RG`, `TFSTATE_ACCOUNT`.
- With `AZURE_TENANT_ID` empty, these **skip** (and a skipped job still satisfies a required
  check, D-018): `terraform plan (dev)`, `apply`, `abac-check` (manual only, not required)
  and the `push to ACR` job of `build`. These **fail**: `evals` (a required check) on a PR that
  changes the prompt, model or worker AI code, and the nightly `config` job of `aks-power`
  (a red scheduled run). So disable the `evals`, `aks-power`, `apply`, `build` and `runner`
  workflows, and drop the `evals` required check from branch protection (a branch-protection
  change, so the owner decides).
- Resource provider registrations are free and can stay.
