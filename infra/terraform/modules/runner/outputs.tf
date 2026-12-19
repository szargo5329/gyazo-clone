output "vm_name" {
  description = "Name of the runner VM (az ssh vm -n / az vm start -n)."
  value       = azurerm_linux_virtual_machine.runner.name
}

output "vm_id" {
  description = "Resource ID of the runner VM (scope of the operator's Virtual Machine Administrator Login role in infra/bootstrap)."
  value       = azurerm_linux_virtual_machine.runner.id
}

output "public_ip_address" {
  description = "Static public IPv4 address of the runner VM (not secret; SSH is limited to the admin /32 by the NSG)."
  value       = azurerm_public_ip.runner.ip_address
}

output "identity_principal_id" {
  description = "Principal ID of the VM's system-assigned identity. Must hold no role assignments (D-044)."
  value       = azurerm_linux_virtual_machine.runner.identity[0].principal_id
}
