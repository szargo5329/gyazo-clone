output "api_identity_id" {
  description = "Resource ID of the API workload identity."
  value       = azurerm_user_assigned_identity.api.id
}

output "api_client_id" {
  description = "Client ID of the API workload identity (service account annotation in M3)."
  value       = azurerm_user_assigned_identity.api.client_id
}

output "api_principal_id" {
  description = "Principal (object) ID of the API workload identity."
  value       = azurerm_user_assigned_identity.api.principal_id
}

output "worker_identity_id" {
  description = "Resource ID of the worker workload identity."
  value       = azurerm_user_assigned_identity.worker.id
}

output "worker_client_id" {
  description = "Client ID of the worker workload identity (service account annotation in M3)."
  value       = azurerm_user_assigned_identity.worker.client_id
}

output "worker_principal_id" {
  description = "Principal (object) ID of the worker workload identity."
  value       = azurerm_user_assigned_identity.worker.principal_id
}

output "smoke_identity_id" {
  description = "Resource ID of the smoke-test workload identity."
  value       = azurerm_user_assigned_identity.smoke.id
}

output "smoke_client_id" {
  description = "Client ID of the smoke-test workload identity (smoke service account and SecretProviderClass, D-030)."
  value       = azurerm_user_assigned_identity.smoke.client_id
}

output "smoke_principal_id" {
  description = "Principal (object) ID of the smoke-test workload identity."
  value       = azurerm_user_assigned_identity.smoke.principal_id
}

output "keda_identity_id" {
  description = "Resource ID of the KEDA operator identity (D-039)."
  value       = azurerm_user_assigned_identity.keda.id
}

output "keda_client_id" {
  description = "Client ID of the KEDA operator identity: keda-operator ServiceAccount annotation and TriggerAuthentication identityId (D-039)."
  value       = azurerm_user_assigned_identity.keda.client_id
}

output "keda_principal_id" {
  description = "Principal (object) ID of the KEDA operator identity."
  value       = azurerm_user_assigned_identity.keda.principal_id
}
