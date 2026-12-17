locals {
  e2e_vms = {
    t-gate = {
      vm_id     = 200
      ip        = "192.168.250.10/22"
      cores     = 2
      memory_mb = 2048
    }
    t-smb = {
      vm_id     = 201
      ip        = "192.168.250.11/22"
      cores     = 1
      memory_mb = 1024
    }
  }
}

resource "proxmox_virtual_environment_vm" "e2e" {
  for_each = local.e2e_vms

  name          = each.key
  node_name     = var.node_name
  vm_id         = each.value.vm_id
  started       = true
  scsi_hardware = "virtio-scsi-single"

  clone {
    vm_id        = var.template_vm_id
    datastore_id = "local-zfs"
    full         = true
  }

  agent {
    enabled = true
  }

  cpu {
    cores = each.value.cores
    type  = "x86-64-v2-AES"
  }

  memory {
    dedicated = each.value.memory_mb
  }

  disk {
    datastore_id = "local-zfs"
    interface    = "scsi0"
    size         = 20
    file_format  = "raw"
    discard      = "on"
    iothread     = true
  }

  network_device {
    bridge = var.bridge
  }

  initialization {
    datastore_id = "local-zfs"

    dns {
      servers = [var.gateway, "10.0.2.3"]
    }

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
