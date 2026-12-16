variable "proxmox_endpoint" {
  description = "Proxmox VE API endpoint URL"
  type        = string
  default     = "https://127.0.0.1:8006/"
}

variable "proxmox_api_token" {
  description = "Proxmox VE API token (e.g., tofu@pve!e2e=<secret>)"
  type        = string
  sensitive   = true
}

variable "proxmox_insecure" {
  description = "Allow self-signed TLS certificates on disposable E2E Proxmox"
  type        = bool
  default     = true
}

variable "node_name" {
  description = "Target Proxmox node name"
  type        = string
  default     = "pve-e2e-a"
}

variable "template_vm_id" {
  description = "Ubuntu 24.04 cloud-init base template VM ID for infra VMs"
  type        = number
  default     = 9900
}

variable "bridge" {
  description = "Proxmox bridge name for the isolated 192.168.248.0/22 network"
  type        = string
  default     = "vmbr1"
}

variable "gateway" {
  description = "Default gateway IP on the isolated E2E bridge"
  type        = string
  default     = "192.168.248.1"
}

variable "admin_user" {
  description = "Provisioning admin username injected via cloud-init"
  type        = string
  default     = "gop"
}

variable "ssh_public_key" {
  description = "SSH public key injected into cloud-init for admin_user"
  type        = string
}
