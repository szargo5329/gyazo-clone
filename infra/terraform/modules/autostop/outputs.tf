output "workflow_id" {
  description = "Resource ID of the nightly-stop Logic App."
  value       = azurerm_logic_app_workflow.this.id
}

output "workflow_name" {
  description = "Name of the nightly-stop Logic App (for run history in the portal or az CLI)."
  value       = azurerm_logic_app_workflow.this.name
}

output "identity_principal_id" {
  description = "Principal (object) ID of the stop identity (holds only the custom AKS stop role, at cluster scope)."
  value       = azurerm_user_assigned_identity.this.principal_id
}
