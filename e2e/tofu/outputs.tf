output "vm_ips" {
  description = "Static IPv4 addresses assigned to E2E cluster VMs"
  value = {
    for name, cfg in local.e2e_vms : name => split("/", cfg.ip)[0]
  }
}
