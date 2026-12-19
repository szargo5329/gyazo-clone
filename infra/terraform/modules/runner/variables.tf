variable "env" {
  description = "Environment name used in resource names (e.g. dev)."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for the runner VM and its network resources (the VNet's resource group)."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "virtual_network_name" {
  description = "Name of the existing VNet that gets the runner subnet."
  type        = string
}

variable "subnet_prefix" {
  description = "Address prefix of snet-runner. Must be free inside the VNet address space."
  type        = string
  default     = "10.20.9.0/27"

  validation {
    condition     = can(cidrhost(var.subnet_prefix, 0))
    error_message = "The subnet_prefix must be a valid IPv4 CIDR."
  }
}

variable "admin_username" {
  description = "Local admin user that holds the break-glass SSH key. Day-to-day logins use Entra ID (az ssh vm)."
  type        = string
  default     = "gyazoadmin"
}

variable "admin_ssh_public_key" {
  description = "Break-glass OpenSSH public key for admin_username (public part only; the private key never enters Terraform)."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256) [A-Za-z0-9+/=]+", var.admin_ssh_public_key))
    error_message = "The admin_ssh_public_key must be an OpenSSH public key (ssh-ed25519, ssh-rsa or ecdsa-sha2-nistp256)."
  }
}

variable "vm_size" {
  description = "VM size. Changing it changes cost (ask list)."
  type        = string
  default     = "Standard_D2als_v7" # Basv2 quota 0 (increase refused), B2s not offered in centralus (D-055 addendum)
}

variable "os_disk_size_gb" {
  description = "OS disk size in GiB (StandardSSD_LRS)."
  type        = number
  default     = 32
}

variable "public_ip_zones" {
  description = "Availability zones of the runner's public IP. Set explicitly so a server-side default doesn't show up as a forced replacement."
  type        = list(string)
  default     = ["1", "2", "3"]
}

variable "auto_shutdown_enabled" {
  description = "Create the nightly deallocate schedule (cost backstop). Needs the Microsoft.DevTestLab resource provider registered."
  type        = bool
  default     = true
}

variable "auto_shutdown_time" {
  description = "Daily shutdown time as HHmm in auto_shutdown_timezone."
  type        = string
  default     = "0300"

  validation {
    condition     = can(regex("^([01][0-9]|2[0-3])[0-5][0-9]$", var.auto_shutdown_time))
    error_message = "The auto_shutdown_time must be HHmm (24 h)."
  }
}

variable "auto_shutdown_timezone" {
  description = "Windows time zone ID for the shutdown schedule (e.g. UTC)."
  type        = string
  default     = "UTC"
}

variable "tags" {
  description = "Tags applied to every taggable resource."
  type        = map(string)
}
