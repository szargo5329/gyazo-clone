# Workload identities for the API, worker and smoke-test pods (D-005, D-030) and the KEDA
# operator (D-039), federated to the AKS OIDC issuer (D-021) so only the matching
# Kubernetes service account can use them.
#
# Every role below must be on the ci-apply ABAC allowlist in infra/bootstrap/roles.tf,
# otherwise CI's apply is denied when creating it.

resource "azurerm_user_assigned_identity" "api" {
  name                = "id-gyazo-api-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_user_assigned_identity" "worker" {
  name                = "id-gyazo-worker-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# In-cluster post-deploy smoke test (D-030). It tests through the public API, so it only
# needs to read the owner API key: no storage roles.
resource "azurerm_user_assigned_identity" "smoke" {
  name                = "id-gyazo-smoke-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# KEDA operator (managed add-on, D-039): reads the image-jobs queue length for the worker's
# ScaledObject. Its own identity, not the worker's: the operator is cluster-wide, and the
# worker identity holds blob, table, message-send and message-delete rights.
# The add-on owns the kube-system/keda-operator ServiceAccount, so its
# azure.workload.identity/client-id annotation (plus an operator restart) is a manual
# runbook step outside Terraform (D-039 known gap).
resource "azurerm_user_assigned_identity" "keda" {
  name                = "id-gyazo-keda-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

locals {
  # Static keys so for_each is known at plan time; scopes are the narrowest each
  # role supports (container / queue / table rather than the account).
  api_roles = {
    blob_contributor = {
      role  = "Storage Blob Data Contributor"
      scope = var.images_container_id
    }
    # The user delegation key (needed to sign user-delegation SAS, D-004) is an
    # account-level blobServices action, so container scope isn't enough.
    blob_delegator = {
      role  = "Storage Blob Delegator"
      scope = var.storage_account_id
    }
    table_contributor = {
      role  = "Storage Table Data Contributor"
      scope = var.images_table_id
    }
    queue_sender = {
      role  = "Storage Queue Data Message Sender"
      scope = var.image_jobs_queue_id
    }
    kv_secrets_user = {
      role  = "Key Vault Secrets User"
      scope = var.key_vault_id
    }
    # Trace export to App Insights with Entra auth (local auth is off, D-039).
    # App Insights resource scope, not the RG or the workspace.
    appinsights_publisher = {
      role  = "Monitoring Metrics Publisher"
      scope = var.app_insights_id
    }
  }

  worker_roles = {
    blob_contributor = {
      role  = "Storage Blob Data Contributor"
      scope = var.images_container_id
    }
    queue_processor = {
      role  = "Storage Queue Data Message Processor"
      scope = var.image_jobs_queue_id
    }
    # AI overview retries (D-043 retry addendum): the worker puts a delayed, overview-only
    # message back on image-jobs. Put Message only (messages/add/action); same queue scope.
    queue_sender = {
      role  = "Storage Queue Data Message Sender"
      scope = var.image_jobs_queue_id
    }
    # worker_queue_depth metric (D-031, D-032): Get Queue Metadata (approximate message
    # count) needs queueServices/queues/read, which Message Processor lacks. Its only
    # data action (messages/read, peek) is already covered by Message Processor, so this
    # adds no message access. Same queue scope.
    queue_reader = {
      role  = "Storage Queue Data Reader"
      scope = var.image_jobs_queue_id
    }
    table_contributor = {
      role  = "Storage Table Data Contributor"
      scope = var.images_table_id
    }
    # Same as the api's grant (D-039).
    appinsights_publisher = {
      role  = "Monitoring Metrics Publisher"
      scope = var.app_insights_id
    }
    # M-AI overview (D-043): inference only (no key read, no deployment management).
    # Account scope, the narrowest the role supports.
    openai_user = {
      role  = "Cognitive Services OpenAI User"
      scope = var.openai_account_id
    }
  }

  # Read the owner API key only (same vault scope as the api's grant). No storage roles:
  # the smoke test goes through the public API like any client (D-030).
  smoke_roles = {
    kv_secrets_user = {
      role  = "Key Vault Secrets User"
      scope = var.key_vault_id
    }
  }

  # KEDA azure-queue scaler (D-039): it peeks up to 32 messages for an exact visible count
  # (messages/read) and falls back to Get Queue Metadata, the approximate count
  # (queues/read), above that (KEDA scaler source, from memory: untested here). Storage
  # Queue Data Reader is the narrowest built-in role with both. Queue scope only; a wider scope is a new owner ask. Peek can
  # read message bodies, which hold an image ID (and, after M4, a traceparent) only.
  keda_roles = {
    queue_reader = {
      role  = "Storage Queue Data Reader"
      scope = var.image_jobs_queue_id
    }
  }
}

# Trust tokens for system:serviceaccount:<namespace>:<sa> issued by the cluster.
# A cluster rebuild changes the issuer URL, which replaces these credentials.
resource "azurerm_federated_identity_credential" "api" {
  name                      = "aks-gyazo-${var.env}"
  user_assigned_identity_id = azurerm_user_assigned_identity.api.id
  audience                  = ["api://AzureADTokenExchange"]
  issuer                    = var.oidc_issuer_url
  subject                   = "system:serviceaccount:${var.k8s_namespace}:${var.api_service_account}"
}

resource "azurerm_federated_identity_credential" "worker" {
  name                      = "aks-gyazo-${var.env}"
  user_assigned_identity_id = azurerm_user_assigned_identity.worker.id
  audience                  = ["api://AzureADTokenExchange"]
  issuer                    = var.oidc_issuer_url
  subject                   = "system:serviceaccount:${var.k8s_namespace}:${var.worker_service_account}"
}

resource "azurerm_federated_identity_credential" "smoke" {
  name                      = "aks-gyazo-${var.env}"
  user_assigned_identity_id = azurerm_user_assigned_identity.smoke.id
  audience                  = ["api://AzureADTokenExchange"]
  issuer                    = var.oidc_issuer_url
  subject                   = "system:serviceaccount:${var.k8s_namespace}:${var.smoke_service_account}"
}

# The managed KEDA add-on runs the operator as kube-system/keda-operator.
resource "azurerm_federated_identity_credential" "keda" {
  name                      = "aks-gyazo-${var.env}"
  user_assigned_identity_id = azurerm_user_assigned_identity.keda.id
  audience                  = ["api://AzureADTokenExchange"]
  issuer                    = var.oidc_issuer_url
  subject                   = "system:serviceaccount:${var.keda_namespace}:${var.keda_service_account}"
}

resource "azurerm_role_assignment" "api" {
  for_each = local.api_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.api.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "worker" {
  for_each = local.worker_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.worker.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "smoke" {
  for_each = local.smoke_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.smoke.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "keda" {
  for_each = local.keda_roles

  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = azurerm_user_assigned_identity.keda.principal_id
  principal_type       = "ServicePrincipal"
}
