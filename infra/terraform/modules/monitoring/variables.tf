variable "env" {
  description = "Environment name used in resource names (e.g. dev)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for the monitor workspace, data collection endpoint/rule and dashboard."
  type        = string
}

variable "resource_group_id" {
  description = "ID of the same resource group (parent of the azapi dashboard resource)."
  type        = string

  validation {
    condition     = can(regex("^/subscriptions/[^/]+/resourceGroups/[^/]+$", var.resource_group_id))
    error_message = "The resource_group_id value must be a resource group ID."
  }
}

variable "location" {
  description = "Azure region (the same as the cluster, so the DCE is in the cluster's region)."
  type        = string
}

variable "cluster_id" {
  description = "ID of the AKS cluster whose metrics add-on (monitor_metrics) sends to this workspace."
  type        = string
}

variable "cluster_name" {
  description = "Name of the AKS cluster; part of the MSProm-<location>-<cluster> DCE/DCR/DCRA names the add-on convention uses."
  type        = string
}

variable "dashboard_json" {
  description = "Grafana dashboard model (JSON string) deployed as the definition of the Azure Monitor dashboard with Grafana."
  type        = string

  validation {
    condition     = can(jsondecode(var.dashboard_json))
    error_message = "The dashboard_json value must be valid JSON."
  }
}

variable "alert_rules_yaml" {
  description = "Prometheus rule file (YAML string, observability/rules/slo.yml); one alert rule group is created per group in it."
  type        = string

  validation {
    condition     = can(yamldecode(var.alert_rules_yaml).groups[0].rules)
    error_message = "The alert_rules_yaml value must be a Prometheus rule file with at least one group."
  }
}

variable "experiment_alerts_enabled" {
  description = "Enable the alert rules labelled severity=experiment (short-window rules for failure experiments, D-039). Keep false outside an experiment."
  type        = bool
  default     = false
}

variable "log_daily_quota_gb" {
  description = "Daily ingestion cap of the Log Analytics workspace in GB (cost backstop, D-039)."
  type        = number
  default     = 0.2
}

variable "appinsights_daily_cap_gb" {
  description = "Daily data cap of Application Insights in GB (cost backstop, D-039)."
  type        = number
  default     = 0.2
}

variable "tags" {
  description = "Tags applied to every taggable resource."
  type        = map(string)
}
