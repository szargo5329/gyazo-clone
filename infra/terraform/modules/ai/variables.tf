# B3 trigger test (M-AI): a change here must start the eval suite. Throwaway, never merged.
variable "env" {
  description = "Environment name used in resource names (e.g. dev)."
  type        = string
}

variable "suffix" {
  description = "Random lowercase alphanumeric suffix that makes the globally unique custom subdomain."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]{3,10}$", var.suffix))
    error_message = "The suffix must be 3-10 lowercase letters/digits."
  }
}

variable "resource_group_name" {
  description = "Resource group to create the Azure OpenAI account in."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "model_name" {
  description = "OpenAI model name; also used as the deployment name (D-043)."
  type        = string
  default     = "gpt-4.1-mini"
}

variable "model_version" {
  description = "Pinned model version (D-043; retires 2027-04-14)."
  type        = string
  default     = "2025-04-14"
}

variable "sku_name" {
  description = "Deployment SKU. centralus has 0 DataZoneStandard quota for gpt-4.1-mini on this subscription, so the default is GlobalStandard (global processing; owner-approved 2026-12-13, D-043)."
  type        = string
  default     = "GlobalStandard"

  validation {
    condition     = contains(["GlobalStandard", "DataZoneStandard"], var.sku_name)
    error_message = "The sku_name must be GlobalStandard or DataZoneStandard."
  }
}

variable "capacity" {
  description = "Deployment capacity in thousands of tokens per minute. The SKU is pay per token, so capacity is a rate cap, not a cost driver. 50 (50k TPM) leaves room for a 30-image eval run, where 10k TPM would throttle it."
  type        = number
  default     = 50

  validation {
    condition     = var.capacity >= 1 && var.capacity <= 100
    error_message = "Capacity must be between 1 and 100 (thousand TPM); raising it further is an owner decision."
  }
}

variable "tags" {
  description = "Tags applied to every taggable resource."
  type        = map(string)
}
