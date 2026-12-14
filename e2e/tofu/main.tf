locals {
  e2e_vms = {
    t-gates = {
      vm_id         = 200
      ip            = "192.168.250.10/24"
      cores         = 2
      memory_mb     = 2048
      extra_disk_gb = 0
    }
    t-nas = {
      vm_id         = 201
      ip            = "192.168.250.11/24"
      cores         = 1
      memory_mb     = 1024
      extra_disk_gb = 0
    }
    t-ml-1 = {
      vm_id         = 211
      ip            = "192.168.250.21/24"
      cores         = 2
      memory_mb     = 2048
      extra_disk_gb = 0
    }
    t-ml-2 = {
      vm_id         = 212
      ip            = "192.168.250.22/24"
      cores         = 2
      memory_mb     = 2048
      extra_disk_gb = 2
    }
    t-ml-3 = {
      vm_id         = 213
      ip            = "192.168.250.23/24"
      cores         = 2
      memory_mb     = 2048
      extra_disk_gb = 0
    }
  }
}

resource "proxmox_virtual_environment_vm" "e2e" {
  for_each = local.e2e_vms

  name          = each.key
  node_name     = var.node_name
  vm_id         = each.value.vm_id
  started       = true
  scsi_hardware = "virtio-scsi-pci"

  clone {
    vm_id        = var.template_vm_id
    datastore_id = "local-lvm"
    full         = true
  }

  agent {
    enabled = false
  }

  cpu {
    cores = each.value.cores
    type  = "x86-64-v2-AES"
  }

  memory {
    dedicated = each.value.memory_mb
  }

  disk {
    datastore_id = "local-lvm"
    interface    = "scsi0"
    size         = 20
    file_format  = "raw"
  }

  dynamic "disk" {
    for_each = each.value.extra_disk_gb > 0 ? [each.value.extra_disk_gb] : []
    content {
      datastore_id = "local-lvm"
      interface    = "scsi1"
      size         = disk.value
      file_format  = "raw"
    }
  }

  network_device {
    bridge = var.bridge
  }

  initialization {
    datastore_id = "local-lvm"

    dns {
      servers = ["10.0.2.3", "1.1.1.1"]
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
