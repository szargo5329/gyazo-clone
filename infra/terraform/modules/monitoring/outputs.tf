output "workspace_id" {
  description = "ID of the Azure Monitor workspace (managed Prometheus) holding the cluster's metrics."
  value       = azurerm_monitor_workspace.this.id
}

output "workspace_name" {
  description = "Name of the Azure Monitor workspace."
  value       = azurerm_monitor_workspace.this.name
}

output "prometheus_query_endpoint" {
  description = "PromQL query endpoint of the workspace (data source URL for Grafana)."
  value       = azurerm_monitor_workspace.this.query_endpoint
}

output "data_collection_rule_id" {
  description = "ID of the Prometheus data collection rule associated with the cluster."
  value       = azurerm_monitor_data_collection_rule.prometheus.id
}

output "dashboard_id" {
  description = "ID of the Azure Monitor dashboard with Grafana (gyazo RED dashboard)."
  value       = azapi_resource.dashboard.id
}
