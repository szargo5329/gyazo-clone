# Workload plane for dev. CI may apply this config (ci-apply), so it must never
# grant CI anything: CI's own role assignments live in infra/bootstrap.

data "azurerm_client_config" "current" {}

# Created by infra/bootstrap so that CI role assignments can target it.
data "azurerm_resource_group" "this" {
  name = "rg-gyazo-${var.env}"
}

locals {
  tags = {
    project    = "gyazo-clone"
    env        = var.env
    owner      = var.owner
    managed_by = "terraform"
    repo       = var.github_repo
  }
}

# One suffix for all globally unique names (ACR, storage, Key Vault). Kept in state,
# so names are stable across applies.
resource "random_string" "suffix" {
  length  = 5
  lower   = true
  numeric = true
  upper   = false
  special = false
}

module "network" {
  source = "../../modules/network"

  env                 = var.env
  suffix              = random_string.suffix.result
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  tags                = local.tags
}

module "registry" {
  source = "../../modules/registry"

  env                 = var.env
  suffix              = random_string.suffix.result
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  tags                = local.tags
}

module "storage" {
  source = "../../modules/storage"

  env                 = var.env
  suffix              = random_string.suffix.result
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  tags                = local.tags
}

module "keyvault" {
  source = "../../modules/keyvault"

  env                 = var.env
  suffix              = random_string.suffix.result
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  tags                = local.tags
}

# Depends on network + registry only; identity consumes its issuer URL, so there's no cycle.
module "aks" {
  source = "../../modules/aks"

  env                  = var.env
  resource_group_name  = data.azurerm_resource_group.this.name
  resource_group_id    = data.azurerm_resource_group.this.id
  location             = var.location
  tenant_id            = data.azurerm_client_config.current.tenant_id
  aks_subnet_id        = module.network.aks_subnet_id
  gateway_public_ip_id = module.network.gateway_public_ip_id
  acr_id               = module.registry.id
  node_vm_size         = "Standard_D4s_v6" # D-037: room for KEDA add-on, tracing, M-AI processor
  keda_enabled         = true              # D-039: managed KEDA add-on
  tags                 = local.tags
}

# On-time nightly AKS stop from an Azure Logic App (D-052); aks-power.yml stays as the
# manual start/stop and a late backup. Needs the Microsoft.Logic resource provider
# registered first (owner step) and the bootstrap custom role "gyazo AKS stop (<env>)"
# applied before this module's role assignment.
module "autostop" {
  source = "../../modules/autostop"

  env                 = var.env
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  cluster_id          = module.aks.id
  tags                = local.tags
}

# Managed Prometheus + Azure Monitor dashboard with Grafana (D-031, D-032). Needs the
# Microsoft.Monitor, Microsoft.Dashboard and Microsoft.Insights resource providers
# registered in the subscription first (owner step; azurerm 5.x registers none by default).
module "monitoring" {
  source = "../../modules/monitoring"

  env                 = var.env
  resource_group_name = data.azurerm_resource_group.this.name
  resource_group_id   = data.azurerm_resource_group.this.id
  location            = var.location
  cluster_id          = module.aks.id
  cluster_name        = module.aks.name
  dashboard_json      = file("${path.module}/../../../../observability/dashboards/gyazo-red.json")
  # D-039: the same file promtool tests in CI, so the deployed rules can't drift from it.
  alert_rules_yaml = file("${path.module}/../../../../observability/rules/slo.yml")
  # true only during experiment 2 (short-window rule); false otherwise so it sends no
  # experiment noise. Experiment 2 ran 2026-12-11 UTC (experiments/02-break-storage/plan.md
  # step 5.6.4).
  experiment_alerts_enabled = false
  tags                      = local.tags
}

# Azure OpenAI account + gpt-4.1-mini deployment for the M-AI overview (D-043). Needs the
# Microsoft.CognitiveServices resource provider registered first (owner step). The
# worker's role on it is granted in the identity module; that role must be on the
# bootstrap ABAC allowlist, so this applies after the bootstrap change.
module "ai" {
  source = "../../modules/ai"

  env                 = var.env
  suffix              = random_string.suffix.result
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  tags                = local.tags
}

module "identity" {
  source = "../../modules/identity"

  env                 = var.env
  resource_group_name = data.azurerm_resource_group.this.name
  location            = var.location
  storage_account_id  = module.storage.account_id
  images_container_id = module.storage.images_container_id
  image_jobs_queue_id = module.storage.image_jobs_queue_id
  images_table_id     = module.storage.images_table_id
  key_vault_id        = module.keyvault.id
  app_insights_id     = module.monitoring.app_insights_id
  openai_account_id   = module.ai.account_id
  oidc_issuer_url     = module.aks.oidc_issuer_url
  tags                = local.tags
}

# M8 self-hosted runner VM (D-044, D-055). Off by default: merging this creates nothing.
# The owner flips runner_enabled after approving the VM, its public IP and the cost.
# Inbound SSH is not in Terraform (the owner's IP would land in the public tfplan
# artifact): the owner adds and removes a /32 NSG rule by hand while working on the VM
# (ansible/README.md). The operator's Entra login role on the VM is granted in
# infra/bootstrap (runner_login_enabled) after the VM exists, because ci-apply can't
# assign roles to users.
module "runner" {
  source = "../../modules/runner"
  count  = var.runner_enabled ? 1 : 0

  env                  = var.env
  resource_group_name  = data.azurerm_resource_group.this.name
  location             = var.location
  virtual_network_name = module.network.vnet_name
  admin_ssh_public_key = var.runner_admin_ssh_public_key
  tags                 = local.tags
}
