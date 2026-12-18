variable "env" {
  description = "Environment name used in resource names (e.g. dev)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for the Logic App and its identity."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "cluster_id" {
  description = "Resource ID of the AKS cluster to stop. Also the scope of the stop identity's only role assignment."
  type        = string

  validation {
    condition     = can(regex("^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft.ContainerService/managedClusters/[^/]+$", var.cluster_id))
    error_message = "The cluster_id value must be an AKS managed cluster resource ID."
  }
}

variable "stop_hour_utc" {
  description = "Hour (UTC, 0-23) of the daily stop."
  type        = number
  default     = 6

  validation {
    condition     = var.stop_hour_utc >= 0 && var.stop_hour_utc <= 23 && floor(var.stop_hour_utc) == var.stop_hour_utc
    error_message = "The stop_hour_utc value must be an integer from 0 to 23."
  }
}

variable "stop_minute_utc" {
  description = "Minute (0-59) of the daily stop."
  type        = number
  default     = 17

  validation {
    condition     = var.stop_minute_utc >= 0 && var.stop_minute_utc <= 59 && floor(var.stop_minute_utc) == var.stop_minute_utc
    error_message = "The stop_minute_utc value must be an integer from 0 to 59."
  }
}

variable "aks_api_version" {
  description = "Microsoft.ContainerService api-version for the cluster GET and stop calls (GA, no -preview)."
  type        = string
  default     = "2026-09-01"

  validation {
    condition     = can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}$", var.aks_api_version))
    error_message = "The aks_api_version value must be a GA api-version (YYYY-MM-DD, no -preview suffix)."
  }
}

variable "enabled" {
  description = "Whether the Logic App runs on schedule. false keeps the resources but pauses the nightly stop."
  type        = bool
  default     = true
}

variable "tags" {
  description = "Tags applied to every taggable resource."
  type        = map(string)
}
