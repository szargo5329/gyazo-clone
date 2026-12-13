output "account_id" {
  description = "Resource ID of the Azure OpenAI account (scope for Cognitive Services OpenAI User grants)."
  value       = azurerm_cognitive_account.this.id
}

output "account_name" {
  description = "Name of the Azure OpenAI account."
  value       = azurerm_cognitive_account.this.name
}

output "endpoint" {
  description = "Azure OpenAI endpoint (https://<custom subdomain>.openai.azure.com/). Non-secret; goes in the worker ConfigMap."
  value       = azurerm_cognitive_account.this.endpoint
}

output "deployment_name" {
  description = "Model deployment name the worker calls. Non-secret; goes in the worker ConfigMap."
  value       = azurerm_cognitive_deployment.overview.name
}
