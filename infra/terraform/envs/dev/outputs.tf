output "resource_group_name" {
  description = "Workload resource group."
  value       = data.azurerm_resource_group.this.name
}

output "aks_subnet_id" {
  description = "AKS node subnet ID (input to the M3 cluster)."
  value       = module.network.aks_subnet_id
}

output "acr_login_server" {
  description = "Container registry login server."
  value       = module.registry.login_server
}

output "storage_account_name" {
  description = "App storage account name."
  value       = module.storage.account_name
}

output "key_vault_name" {
  description = "Key Vault name (target of the manual `az keyvault secret set`)."
  value       = module.keyvault.name
}

output "key_vault_uri" {
  description = "Key Vault URI."
  value       = module.keyvault.vault_uri
}

output "api_identity_client_id" {
  description = "Client ID of id-gyazo-api-<env>."
  value       = module.identity.api_client_id
}

output "worker_identity_client_id" {
  description = "Client ID of id-gyazo-worker-<env>."
  value       = module.identity.worker_client_id
}

output "smoke_identity_client_id" {
  description = "Client ID of id-gyazo-smoke-<env>: identity.smoke.clientId in deploy/helm/gyazo/values.yaml (D-030)."
  value       = module.identity.smoke_client_id
}

output "keda_identity_client_id" {
  description = "Client ID of id-gyazo-keda-<env>: kube-system/keda-operator ServiceAccount annotation and the TriggerAuthentication identityId (identity.keda.clientId in deploy/helm/gyazo/values.yaml, D-039)."
  value       = module.identity.keda_client_id
}

output "app_insights_connection_string" {
  description = "Application Insights connection string for the hand-made appinsights-connection ConfigMap (deploy/argocd/README.md; identifier once local auth is off; not committed). Read with terraform output -raw."
  value       = module.monitoring.app_insights_connection_string
  sensitive   = true
}

output "openai_endpoint" {
  description = "Azure OpenAI endpoint for the worker ConfigMap (non-secret; Entra auth only, D-043)."
  value       = module.ai.endpoint
}

output "openai_deployment_name" {
  description = "Azure OpenAI deployment name for the worker ConfigMap (D-043)."
  value       = module.ai.deployment_name
}

output "openai_account_id" {
  description = "Resource ID of the Azure OpenAI account (scope of the CI eval identity's Cognitive Services OpenAI User grant in infra/bootstrap, D-043)."
  value       = module.ai.account_id
}

output "aks_cluster_name" {
  description = "AKS cluster name (az aks get-credentials -n)."
  value       = module.aks.name
}

output "aks_node_resource_group" {
  description = "AKS-managed node resource group (MC_*)."
  value       = module.aks.node_resource_group
}

output "aks_oidc_issuer_url" {
  description = "AKS OIDC issuer URL (issuer of the workload identity federated credentials)."
  value       = module.aks.oidc_issuer_url
}

output "gateway_public_ip_name" {
  description = "Gateway public IP name (service.beta.kubernetes.io/azure-pip-name annotation)."
  value       = module.network.gateway_public_ip_name
}

output "gateway_public_ip_address" {
  description = "Gateway static public IP address."
  value       = module.network.gateway_public_ip_address
}

output "gateway_fqdn" {
  description = "Public hostname of the app (Gateway listener / cert-manager HTTP-01, D-011)."
  value       = module.network.gateway_fqdn
}

output "runner_vm_name" {
  description = "Runner VM name (az ssh vm -n), or null when runner_enabled is false."
  value       = one(module.runner[*].vm_name)
}

output "runner_vm_id" {
  description = "Runner VM resource ID (scope of the operator login role in infra/bootstrap), or null when runner_enabled is false."
  value       = one(module.runner[*].vm_id)
}

output "runner_public_ip_address" {
  description = "Runner VM public IPv4 address (not secret), or null when runner_enabled is false."
  value       = one(module.runner[*].public_ip_address)
}
