# M8 self-hosted GitHub Actions runner VM (D-044, D-055). Configured by ansible/, not
# by cloud-init: Terraform makes the machine, Ansible makes it a runner.
#
# Security shape (D-044):
# - No inbound rule in Terraform: the NSG default DenyAllInBound blocks everything from
#   the internet. The operator's SSH rule (allow-ssh-owner, TCP 22 from one /32) is added
#   by hand with `az network nsg rule create` only while working on the VM and deleted
#   afterwards (ansible/README.md). That keeps the owner's IP out of Terraform entirely:
#   apply.yml's tfplan artifact is downloadable from this public repo and holds variable
#   values in clear, sensitive or not.
# - Logins via Entra ID (AADSSHLoginForLinux + `az ssh vm`); the local admin key is
#   break-glass only. Password auth is off.
# - System-assigned identity with NO role assignments. The Entra login extension needs
#   the identity to exist; a job can reach it through IMDS, so it must stay role-less
#   (ansible/ also blocks IMDS for the runner user).
# - The operator's "Virtual Machine Administrator Login" role is granted in
#   infra/bootstrap, not here: ci-apply's ABAC condition only lets it assign roles to
#   service principals, never to users (bootstrap roles.tf).

resource "azurerm_subnet" "runner" {
  name                 = "snet-runner"
  resource_group_name  = var.resource_group_name
  virtual_network_name = var.virtual_network_name
  address_prefixes     = [var.subnet_prefix]

  # Outbound goes through the VM's own public IP (explicit outbound), so no implicit
  # default outbound access is needed.
  default_outbound_access_enabled = false
}

resource "azurerm_network_security_group" "runner" {
  name                = "nsg-gyazo-runner-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags

  # Deliberately no `security_rule` (neither blocks nor `security_rule = []`). In azurerm
  # 5.14 the attribute is Optional+Computed: when it's omitted, Terraform leaves rules it
  # doesn't manage alone, so the hand-made allow-ssh-owner rule causes no drift and isn't
  # removed by an apply. Per the provider docs (v5.14.0, network_security_group), only an
  # explicit `security_rule = []` would remove it, and inline rules would overwrite it.
  # Default rules: DenyAllInBound from the internet; all outbound allowed (the runner
  # needs github.com, *.actions.githubusercontent.com, Ubuntu mirrors).
}

resource "azurerm_subnet_network_security_group_association" "runner" {
  subnet_id                 = azurerm_subnet.runner.id
  network_security_group_id = azurerm_network_security_group.runner.id
}

# Standard static IP: inbound SSH for the operator and the VM's outbound path.
resource "azurerm_public_ip" "runner" {
  name                = "pip-gyazo-runner-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  sku                 = "Standard"
  allocation_method   = "Static"
  zones               = var.public_ip_zones
  tags                = var.tags
}

resource "azurerm_network_interface" "runner" {
  #checkov:skip=CKV_AZURE_119:The public IP is the VM's outbound path and the operator's SSH entry, closed by the subnet NSG except while the operator's hand-made /32 SSH rule exists; Bastion and a NAT gateway were rejected on cost (D-044, D-055).
  name                = "nic-gyazo-runner-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags

  # Dalsv7 sizes require accelerated networking (D-055 addendum). Free.
  accelerated_networking_enabled = true

  ip_configuration {
    name                          = "primary"
    subnet_id                     = azurerm_subnet.runner.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.runner.id
  }
}

resource "azurerm_linux_virtual_machine" "runner" {
  #checkov:skip=CKV_AZURE_50:The AADSSHLoginForLinux extension is how operators log in with Entra ID (D-055); it is the only extension.
  name                = "vm-gyazo-runner-${var.env}"
  resource_group_name = var.resource_group_name
  location            = var.location
  size                = var.vm_size
  tags                = var.tags

  network_interface_ids = [azurerm_network_interface.runner.id]

  admin_username                  = var.admin_username
  disable_password_authentication = true

  admin_ssh_key {
    username   = var.admin_username
    public_key = var.admin_ssh_public_key
  }

  # Dalsv7 sizes only support the NVMe disk controller (D-055 addendum); the Ubuntu
  # 24.04 "server" image supports SCSI and NVMe.
  disk_controller_type = "NVMe"

  # Trusted Launch: the Ubuntu 24.04 "server" SKU is a Gen2 image.
  secure_boot_enabled = true
  vtpm_enabled        = true

  # Needed for the Entra login extension; holds no role assignments (see header).
  identity {
    type = "SystemAssigned"
  }

  os_disk {
    name                 = "osdisk-gyazo-runner-${var.env}"
    caching              = "ReadWrite"
    storage_account_type = "StandardSSD_LRS"
    disk_size_gb         = var.os_disk_size_gb
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }

  # Managed boot diagnostics (no storage account of ours): boot screenshot and serial
  # log for diagnosing a VM that doesn't come up. Not a login path: no account has a
  # password, so the serial console can't log in. If SSH is locked out, recovery is
  # `az vm run-command` (ask list), OS-disk repair (az vm repair), or a rebuild from
  # Terraform and site.yml (D-044 treats the VM as disposable).
  boot_diagnostics {}
}

resource "azurerm_virtual_machine_extension" "entra_ssh" {
  name                       = "AADSSHLoginForLinux"
  virtual_machine_id         = azurerm_linux_virtual_machine.runner.id
  publisher                  = "Microsoft.Azure.ActiveDirectory"
  type                       = "AADSSHLoginForLinux"
  type_handler_version       = "1.0"
  auto_upgrade_minor_version = true
  tags                       = var.tags
}

# Cost backstop: deallocates the VM nightly if it was left running. Starting it again is
# a manual `az vm start`. Needs Microsoft.DevTestLab registered in the subscription.
resource "azurerm_dev_test_global_vm_shutdown_schedule" "runner" {
  count = var.auto_shutdown_enabled ? 1 : 0

  virtual_machine_id    = azurerm_linux_virtual_machine.runner.id
  location              = var.location
  enabled               = true
  daily_recurrence_time = var.auto_shutdown_time
  timezone              = var.auto_shutdown_timezone
  tags                  = var.tags

  notification_settings {
    enabled = false
  }
}
