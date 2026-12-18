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

output "log_analytics_workspace_id" {
  description = "ID of the Log Analytics workspace backing Application Insights."
  value       = azurerm_log_analytics_workspace.this.id
}

output "app_insights_id" {
  description = "ID of the Application Insights resource (scope of the Monitoring Metrics Publisher grants)."
  value       = azurerm_application_insights.this.id
}

output "app_insights_connection_string" {
  description = "Application Insights connection string (an identifier once local auth is off; kept out of git, supplied at deploy time via the hand-made appinsights-connection ConfigMap, deploy/argocd/README.md)."
  value       = azurerm_application_insights.this.connection_string
  sensitive   = true
}

output "action_group_id" {
  description = "ID of the alert action group ag-gyazo-<env> (receivers added by the owner in the portal)."
  value       = azurerm_monitor_action_group.this.id
}

output "alert_rule_group_ids" {
  description = "IDs of the Prometheus alert rule groups, by group name in observability/rules/slo.yml."
  value       = { for k, g in azurerm_monitor_alert_prometheus_rule_group.this : k => g.id }
}
