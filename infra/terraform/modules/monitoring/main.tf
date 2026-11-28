# Metrics for M3 (D-031, D-032): Azure Monitor managed Prometheus fed by the AKS metrics
# add-on (monitor_metrics in modules/aks), plus one "Azure Monitor dashboard with Grafana"
# (the free dashboards in the portal, not Azure Managed Grafana).
#
# The DCE/DCR/DCRA set is what `az aks update --enable-azure-monitor-metrics` would create,
# written out explicitly (Microsoft's sample: github.com/Azure/prometheus-collector,
# AddonTerraformTemplate/main.tf) instead of relying on the workspace's default DCR/DCE.
# Names follow the add-on's MSProm-<location>-<cluster> convention.
#
# No role assignments: the add-on authenticates to the DCR with the cluster's own
# monitoring identity, which AKS sets up (verified 2026-11-28: the workspace ingests the
# add-on's default jobs and the gyazo PodMonitor targets with no role assignment, D-032).
# No recording-rule groups: the dashboard queries the raw app metrics (D-032).

locals {
  msprom_name = "MSProm-${var.location}-${var.cluster_name}"
}

# Creates a managed resource group MA_<name>_<location>_managed holding its default DCE/DCR.
# Its name can't be changed after creation (D-032).
resource "azurerm_monitor_workspace" "this" {
  name                = "amw-gyazo-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_monitor_data_collection_endpoint" "prometheus" {
  name                = substr(local.msprom_name, 0, min(44, length(local.msprom_name)))
  resource_group_name = var.resource_group_name
  location            = var.location
  kind                = "Linux"
  description         = "Ingestion endpoint for the AKS managed Prometheus metrics add-on."
  tags                = var.tags
}

resource "azurerm_monitor_data_collection_rule" "prometheus" {
  name                        = substr(local.msprom_name, 0, min(64, length(local.msprom_name)))
  resource_group_name         = var.resource_group_name
  location                    = var.location
  kind                        = "Linux"
  data_collection_endpoint_id = azurerm_monitor_data_collection_endpoint.prometheus.id
  description                 = "Managed Prometheus: send the AKS metrics add-on scrape to the Azure Monitor workspace."
  tags                        = var.tags

  destinations {
    monitor_account {
      monitor_account_id = azurerm_monitor_workspace.this.id
      name               = "MonitoringAccount1"
    }
  }

  data_flow {
    streams      = ["Microsoft-PrometheusMetrics"]
    destinations = ["MonitoringAccount1"]
  }

  data_sources {
    prometheus_forwarder {
      name    = "PrometheusDataSource"
      streams = ["Microsoft-PrometheusMetrics"]
    }
  }
}

# Deleting this association silently stops metric collection for the cluster.
resource "azurerm_monitor_data_collection_rule_association" "prometheus" {
  name                    = local.msprom_name
  target_resource_id      = var.cluster_id
  data_collection_rule_id = azurerm_monitor_data_collection_rule.prometheus.id
  description             = "Managed Prometheus: AKS cluster to its data collection rule. Deleting it stops metric collection."
}

# ---------------------------------------------------------------------------
# Dashboard as code: observability/dashboards/gyazo-red.json
# ---------------------------------------------------------------------------

# Azure Monitor dashboards with Grafana (free, no Grafana instance to run). Preview API.
resource "azapi_resource" "dashboard" {
  type      = "Microsoft.Dashboard/dashboards@2025-09-01-preview"
  name      = "gyazo-red-${var.env}"
  parent_id = var.resource_group_id
  location  = var.location
  tags      = var.tags
  body = {
    properties = {}
  }
}

# serializedData is a string holding the escaped dashboard JSON (REST spec
# 2025-09-01-preview, DashboardDefinition_Create example). The service accepted the bare
# Grafana model (apply run 46194847561); rendering is checked separately (D-032).
#
# The service rewrites serializedData on every write (adds id, sets title to the resource
# name, uid to the resource ID, bumps version), so the read-back never matches the file and
# the plan would show an update forever. Matching those fields in the file can't fix it,
# because version increments on each write. So body changes are ignored, and a change to
# the file's contents replaces the definition instead (DELETE + PUT; the REST spec has
# DashboardDefinitions_Delete). azapi doesn't replace when the prior trigger value is null,
# so adding the trigger to the existing resource doesn't replace it (D-032, amendment).
resource "azapi_resource" "dashboard_definition" {
  type      = "Microsoft.Dashboard/dashboards/dashboardDefinitions@2025-09-01-preview"
  name      = "default"
  parent_id = azapi_resource.dashboard.id
  body = {
    properties = {
      serializedData = var.dashboard_json
    }
  }

  replace_triggers_external_values = sha256(var.dashboard_json)

  lifecycle {
    ignore_changes = [body]
  }
}
