# Prometheus alert rule groups built from observability/rules/slo.yml (D-039).
#
# A file of its own on purpose: the rule block's `for` attribute (the azurerm schema name)
# is a keyword that checkov's HCL parser can't read, so checkov reports this file as a
# parsing error and skips it. Keeping it apart lets checkov still scan main.tf (workspace,
# App Insights, action group). Nothing in here is security-relevant config beyond the
# PromQL, which promtool tests in CI.

locals {
  alert_rules = yamldecode(var.alert_rules_yaml)

  # Prometheus severity label -> Azure alert severity (0 Critical .. 4 Verbose).
  alert_severity = {
    page       = 1
    ticket     = 2
    experiment = 3
  }

  alert_groups = { for g in local.alert_rules.groups : g.name => g }
}

resource "azurerm_monitor_alert_prometheus_rule_group" "this" {
  for_each = local.alert_groups

  name                = "prg-gyazo-${var.env}-${each.key}"
  resource_group_name = var.resource_group_name
  location            = var.location
  description         = "Alert rules from observability/rules/slo.yml, group ${each.key} (D-039)."
  scopes              = [azurerm_monitor_workspace.this.id, var.cluster_id]
  cluster_name        = var.cluster_name
  interval            = "PT1M"
  rule_group_enabled  = true
  tags                = var.tags

  dynamic "rule" {
    for_each = each.value.rules
    content {
      alert      = rule.value.alert
      expression = rule.value.expr
      # Prometheus duration (e.g. 2m) -> ISO 8601 (PT2M); the precondition below
      # restricts the input to whole s/m/h.
      for         = try("PT${upper(rule.value["for"])}", null)
      severity    = local.alert_severity[rule.value.labels.severity]
      enabled     = rule.value.labels.severity != "experiment" || var.experiment_alerts_enabled
      labels      = rule.value.labels
      annotations = try(rule.value.annotations, null)

      action {
        action_group_id = azurerm_monitor_action_group.this.id
      }

      # Fired -> Resolved in Azure Monitor (A4 evidence needs the resolve too).
      alert_resolution {
        auto_resolved   = true
        time_to_resolve = "PT10M"
      }
    }
  }

  lifecycle {
    precondition {
      condition = alltrue([
        for r in each.value.rules :
        can(r.alert) && (!can(r["for"]) || can(regex("^[0-9]+[smh]$", r["for"])))
      ])
      error_message = "Every rule in observability/rules/slo.yml must be an alert (no recording rules here) with an optional `for` of whole s, m or h."
    }
    precondition {
      condition = alltrue([
        for r in each.value.rules : contains(keys(local.alert_severity), try(r.labels.severity, ""))
      ])
      error_message = "Every alert in observability/rules/slo.yml needs labels.severity of page, ticket or experiment."
    }
  }
}
