# Azure OpenAI account and model deployment for the M-AI screenshot overview (D-043).
# Entra-only: local (key) auth is off, so the account's keys can't be used. Callers
# authenticate with a workload identity holding Cognitive Services OpenAI User, which the
# identity module grants at this account's scope.
resource "azurerm_cognitive_account" "this" {
  #checkov:skip=CKV_AZURE_134:Public endpoint with Entra-only auth by decision (D-043); private endpoint + private DNS deferred for cost (docs/spec.md Later).
  #checkov:skip=CKV_AZURE_247:Outbound is restricted with an empty FQDN allowlist (no egress at all), stricter than the check's non-empty-allowlist test (D-043).
  #checkov:skip=CKV2_AZURE_22:Platform-managed encryption keys; a customer-managed key adds Key Vault key management for no demo benefit (D-043).
  name                = "oai-gyazo-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  kind                = "OpenAI"
  sku_name            = "S0"

  # Globally unique; required for Entra ID auth. Endpoint is https://<subdomain>.openai.azure.com/.
  custom_subdomain_name = "oai-gyazo-${var.env}-${var.suffix}"

  local_auth_enabled            = false # no API keys; Entra tokens only (D-043)
  public_network_access_enabled = true  # D-043: no private endpoint

  # Data loss prevention: outbound access restricted with no FQDN allowlist, so the
  # account can call nothing. The worker sends image bytes inline; no URL fetches.
  outbound_network_access_restricted = true

  # No role grants; present for checkov CKV_AZURE_238 and any later CMK or storage
  # integration. Creates an Entra service principal that holds no permissions.
  identity {
    type = "SystemAssigned"
  }

  tags = var.tags
}

resource "azurerm_cognitive_deployment" "overview" {
  name                 = var.model_name
  cognitive_account_id = azurerm_cognitive_account.this.id

  model {
    format  = "OpenAI"
    name    = var.model_name
    version = var.model_version
  }

  # Pay per token either way. D-043 chose DataZoneStandard (US processing), but the
  # subscription has 0 DataZoneStandard quota for this model in centralus, so the default
  # is GlobalStandard (processing may be anywhere). Owner re-approval of the switch is
  # pending (D-043).
  sku {
    name     = var.sku_name
    capacity = var.capacity
  }

  # Keep the pinned version until it expires, so the eval baseline doesn't shift (D-043).
  version_upgrade_option = "OnceCurrentVersionExpired"
}
