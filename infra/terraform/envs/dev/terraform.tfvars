# Non-secret values only.
location    = "centralus"
env         = "dev"
owner       = "szargo5329"
github_repo = "szargo5329/gyazo-clone"

# M8 runner (D-055), owner-approved 2026-12-18 in chat. Break-glass OpenSSH public key for the
# VM's local admin, public part only (the private key stays on the owner's PC).
runner_enabled              = true
runner_admin_ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBv8Td5b/JQui3fsqGkxIUlEAC5bMvjYeI+ITtWaz/SU gyazo-runner-breakglass"
