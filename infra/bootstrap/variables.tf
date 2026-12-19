# Non-secret defaults live here instead of a terraform.tfvars, because the repo's
# secret-file hook only allowlists infra/terraform/envs/*/terraform.tfvars.

variable "location" {
  description = "Azure region for the platform and dev resource groups."
  type        = string
  default     = "centralus"
}

variable "owner" {
  description = "Value of the required `owner` tag."
  type        = string
  default     = "szargo5329"
}

variable "github_subject_repo" {
  description = <<-EOT
    Repository part of the OIDC `sub` claim GitHub actually sends: `<owner>@<owner_id>/<repo>@<repo_id>`.
    GitHub embeds immutable numeric IDs, so a deleted-and-recreated repo with the same name can't
    reuse this trust. Look up the IDs with: gh api repos/<owner>/<repo> -q '.owner.id, .id'
  EOT
  type        = string
  default     = "szargo5329@63083007/gyazo-clone@1460876206"

  validation {
    condition     = can(regex("^[A-Za-z0-9-]+@[0-9]+/[A-Za-z0-9._-]+@[0-9]+$", var.github_subject_repo))
    error_message = "The github_subject_repo value must look like <owner>@<owner_id>/<repo>@<repo_id>."
  }
}

variable "env" {
  description = "Workload environment whose resource group bootstrap creates and grants CI access to."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev"], var.env)
    error_message = "Only the dev environment exists."
  }
}

variable "openai_eval_grant_enabled" {
  description = <<-EOT
    Grant id-gyazo-ci-eval Cognitive Services OpenAI User on the Azure OpenAI account
    oai-gyazo-<env> (created by the main config, D-043). Default true is the steady state, so a
    routine bootstrap apply never plans to remove the grant. Set false only for the first
    bootstrap apply of a from-scratch rebuild, before the main config has created the account.
  EOT
  type        = bool
  default     = true
}

variable "runner_login_enabled" {
  description = <<-EOT
    Grant the operator who runs bootstrap "Virtual Machine Administrator Login" on the M8 runner VM
    vm-gyazo-runner-<env> (D-055), for Entra ID SSH (az ssh vm). Set true only after the main config
    has created the VM (runner_enabled), because the assignment is scoped to the VM itself.
  EOT
  type        = bool
  default     = true # owner-approved 2026-12-18 (D-055); apply bootstrap after the VM exists
}
