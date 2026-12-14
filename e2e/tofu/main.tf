locals {
  e2e_vms = {
    t-gates = {
      vm_id     = 200
      ip        = "192.168.250.10/24"
      cores     = 2
      memory_mb = 2048
    }
    t-nas = {
      vm_id     = 201
      ip        = "192.168.250.11/24"
      cores     = 1
      memory_mb = 1024
    }
    t-ml-1 = {
      vm_id     = 211
      ip        = "192.168.250.21/24"
      cores     = 2
      memory_mb = 2048
    }
    t-ml-2 = {
      vm_id     = 212
      ip        = "192.168.250.22/24"
      cores     = 2
      memory_mb = 2048
    }
    t-ml-3 = {
      vm_id     = 213
      ip        = "192.168.250.23/24"
      cores     = 2
      memory_mb = 2048
    }
  }
}

resource "proxmox_virtual_environment_vm" "e2e" {
  for_each = local.e2e_vms

  name      = each.key
  node_name = var.node_name
  vm_id     = each.value.vm_id

  clone {
    vm_id = var.template_vm_id
  }

  agent {
    enabled = true
  }

  cpu {
    cores = each.value.cores
  }

  memory {
    dedicated = each.value.memory_mb
  }

  network_device {
    bridge = var.bridge
  }

  initialization {
    ip_config {
      ipv4 {
        address = each.value.ip
        gateway = var.gateway
      }
    }

    user_account {
      username = var.admin_user
      keys     = [var.ssh_public_key]
    }
  }
}
