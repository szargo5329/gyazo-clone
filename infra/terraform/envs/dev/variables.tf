variable "location" {
  description = "Azure region (must match the region bootstrap created rg-gyazo-<env> in)."
  type        = string
}

variable "env" {
  description = "Environment name used in resource names and the env tag."
  type        = string

  validation {
    condition     = contains(["dev"], var.env)
    error_message = "Only the dev environment exists."
  }
}

variable "owner" {
  description = "Value of the required `owner` tag."
  type        = string

  validation {
    condition     = length(var.owner) > 0
    error_message = "The owner value must not be empty."
  }
}

variable "github_repo" {
  description = "GitHub repository (`<owner>/<name>`), recorded as a tag for traceability."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", var.github_repo))
    error_message = "The github_repo value must look like <owner>/<name>."
  }
}

variable "runner_enabled" {
  description = "Create the M8 self-hosted runner VM and its subnet, NSG and public IP (D-055). Off until the owner approves the resources."
  type        = bool
  default     = false
}

variable "runner_admin_ssh_public_key" {
  description = "Break-glass OpenSSH public key for the runner VM's local admin (public part only). Required when runner_enabled is true; null otherwise."
  type        = string
  default     = null
}
