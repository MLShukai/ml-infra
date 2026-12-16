output "vm_ips" {
  description = "Static IPv4 addresses assigned to E2E infra VMs (t-gate, t-smb)"
  value = {
    for name, cfg in local.e2e_vms : name => split("/", cfg.ip)[0]
  }
}
