# On-time nightly AKS stop (D-052). An Azure-side timer replaces GitHub cron as the
# primary stop: GitHub ran the aks-power schedule 6.6-20 h late. aks-power.yml stays as
# a manual start/stop and a late backup.
#
# Flow: recurrence trigger -> GET the cluster -> if powerState is Running, POST /stop.
# The GET guard means an already stopped cluster is a green no-op run, whatever ARM
# answers to a stop on a stopped cluster (not documented). Both calls are ARM calls,
# so the API server's authorized IP ranges don't apply.
#
# Needs the Microsoft.Logic resource provider registered in the subscription first
# (owner step; azurerm 5.x registers none).

# User-assigned rather than system-assigned: the role assignment doesn't churn if the
# Logic App is recreated, the identity is visible and named like the others
# (id-gyazo-*-<env>), and the role assignment can be planned from a known principal.
resource "azurerm_user_assigned_identity" "this" {
  name                = "id-gyazo-aks-stop-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# Custom role defined in infra/bootstrap (roles.tf, aks_stop) with exactly
# managedClusters/read and managedClusters/stop/action, and allowlisted there for
# ci-apply. Looked up by name at apply time (role definitions are listed "at scope and
# above", so the RG-assignable role resolves at cluster scope); the bootstrap apply must
# come first. Review rule: this role only for this identity, only at cluster scope.
# A cluster rebuild deletes this assignment with the cluster; the next apply recreates it.
resource "azurerm_role_assignment" "stop" {
  scope                = var.cluster_id
  role_definition_name = "gyazo AKS stop (${var.env})"
  principal_id         = azurerm_user_assigned_identity.this.principal_id
  principal_type       = "ServicePrincipal" # required by the ci-apply ABAC condition
  description          = "Nightly stop Logic App: read and stop this AKS cluster only (D-052)."
}

resource "azurerm_logic_app_workflow" "this" {
  name                = "logic-gyazo-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  enabled             = var.enabled
  tags                = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.this.id]
  }
}

resource "azurerm_logic_app_trigger_recurrence" "nightly" {
  name         = "nightly"
  logic_app_id = azurerm_logic_app_workflow.this.id
  frequency    = "Day"
  interval     = 1
  time_zone    = "UTC"

  schedule {
    at_these_hours   = [var.stop_hour_utc]
    at_these_minutes = [var.stop_minute_utc]
  }
}

locals {
  cluster_url = "https://management.azure.com${var.cluster_id}"

  # Token for ARM from the user-assigned identity; no secret anywhere.
  msi_auth = {
    type     = "ManagedServiceIdentity"
    identity = azurerm_user_assigned_identity.this.id
    audience = "https://management.azure.com/"
  }

  # Two retries 2 minutes apart, for throttling (429) and 5xx only (Logic Apps never
  # retries other 4xx). The default would be 4 exponential retries; a daily job doesn't
  # need that, and a failed run is a visible signal.
  retry = {
    type     = "fixed"
    count    = 2
    interval = "PT2M"
  }
}

# The built-in HTTP action has no authentication block in azurerm_logic_app_action_http,
# so both calls use the custom action with the workflow-definition JSON.
resource "azurerm_logic_app_action_custom" "get_cluster" {
  name         = "get_cluster"
  logic_app_id = azurerm_logic_app_workflow.this.id

  body = jsonencode({
    type = "Http"
    inputs = {
      method         = "GET"
      uri            = "${local.cluster_url}?api-version=${var.aks_api_version}"
      authentication = local.msi_auth
      retryPolicy    = local.retry
    }
    runAfter = {}
  })
}

resource "azurerm_logic_app_action_custom" "stop_if_running" {
  name         = "stop_if_running"
  logic_app_id = azurerm_logic_app_workflow.this.id

  body = jsonencode({
    type = "If"
    expression = {
      and = [
        { equals = ["@body('get_cluster')?['properties']?['powerState']?['code']", "Running"] }
      ]
    }
    actions = {
      stop_cluster = {
        type = "Http"
        inputs = {
          method         = "POST"
          uri            = "${local.cluster_url}/stop?api-version=${var.aks_api_version}"
          authentication = local.msi_auth
          retryPolicy    = local.retry
        }
        # Stop is a long-running operation (202 + Location). Accepted = done for this
        # job: polling would need more permissions and hold the run for ~10 min. A
        # stop that fails after acceptance shows up as Running in the next day's GET
        # (and in aks-power status).
        operationOptions = "DisableAsyncPattern"
        runAfter         = {}
      }
    }
    # No else branch: an already stopped (or starting/stopping) cluster is a green no-op.
    runAfter = {
      get_cluster = ["Succeeded"]
    }
  })

  # The workflow definition is rejected if runAfter names an action that doesn't exist yet.
  depends_on = [azurerm_logic_app_action_custom.get_cluster]
}
