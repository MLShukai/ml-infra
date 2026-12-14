#!/usr/bin/env bash
# First-boot initialization script for the disposable Proxmox VE E2E host.
set -euo pipefail

E2E_BRIDGE="vmbr1"
E2E_CIDR="192.168.250.1/24"
E2E_SUBNET="192.168.250.0/24"
TEMPLATE_VMID=9000
DEBIAN_IMG_URL="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2"
DEBIAN_DAILY_IMG_URL="https://cloud.debian.org/images/cloud/trixie/daily/latest/debian-13-genericcloud-amd64-daily.qcow2"
DEBIAN_IMG_PATH="/var/lib/vz/template/iso/debian-13-genericcloud-amd64.qcow2"
TOKEN_ENV_FILE="/root/pve-e2e-token.env"
DONE_SENTINEL="/root/.e2e-first-boot-done"

# 0. Disable enterprise/ceph apt repositories so PVE host apt works without subscription.
for src_file in /etc/apt/sources.list.d/pve-enterprise.list \
                /etc/apt/sources.list.d/pve-enterprise.sources \
                /etc/apt/sources.list.d/ceph.list \
                /etc/apt/sources.list.d/ceph.sources; do
    if [ -f "${src_file}" ]; then
        mv -f "${src_file}" "${src_file}.disabled"
    fi
done

# 1. Configure isolated E2E bridge (192.168.250.0/24) with outbound NAT only.
if ! grep -q "iface ${E2E_BRIDGE}" /etc/network/interfaces; then
    cat >> /etc/network/interfaces <<EOF

auto ${E2E_BRIDGE}
iface ${E2E_BRIDGE} inet static
    address ${E2E_CIDR}
    bridge-ports none
    bridge-stp off
    bridge-fd 0
    post-up echo 1 > /proc/sys/net/ipv4/ip_forward
    post-up iptables -C FORWARD -s ${E2E_SUBNET} -d 192.168.200.0/24 -j DROP 2>/dev/null || iptables -I FORWARD 1 -s ${E2E_SUBNET} -d 192.168.200.0/24 -j DROP
    post-up iptables -t nat -C POSTROUTING -s ${E2E_SUBNET} -o vmbr0 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s ${E2E_SUBNET} -o vmbr0 -j MASQUERADE
EOF
    ifup "${E2E_BRIDGE}"
fi

# Ensure PVE cluster filesystem and daemons are ready before pveum/qm calls.
for _ in $(seq 1 30); do
    if pvesh get /version >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
pvesh get /version >/dev/null

# 2. Provision OpenTofu API user and token on Proxmox VE.
if ! pveum user list --output-format json | grep -q '"tofu@pve"'; then
    pveum user add tofu@pve --comment "E2E OpenTofu automation"
fi
pveum aclmod / -user tofu@pve -role Administrator
if [ ! -f "${TOKEN_ENV_FILE}" ]; then
    TOKEN_SECRET=$(pveum user token add tofu@pve e2e --privsep=0 --output-format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])')
    printf 'tofu@pve!e2e=%s\n' "${TOKEN_SECRET}" > "${TOKEN_ENV_FILE}"
    chmod 0600 "${TOKEN_ENV_FILE}"
fi

# 3. Create Debian cloud-init template VM (ID 9000) for OpenTofu cloning.
mkdir -p "$(dirname "${DEBIAN_IMG_PATH}")"
if [ ! -f "${DEBIAN_IMG_PATH}" ]; then
    curl -fsSL "${DEBIAN_IMG_URL}" -o "${DEBIAN_IMG_PATH}" \
        || curl -fsSL "${DEBIAN_DAILY_IMG_URL}" -o "${DEBIAN_IMG_PATH}"
fi

if ! qm status "${TEMPLATE_VMID}" >/dev/null 2>&1; then
    qm create "${TEMPLATE_VMID}" \
        --name debian-13-e2e-template \
        --memory 2048 \
        --cores 2 \
        --net0 "virtio,bridge=${E2E_BRIDGE}" \
        --scsihw virtio-scsi-pci \
        --ostype l26 \
        --agent enabled=0
    qm importdisk "${TEMPLATE_VMID}" "${DEBIAN_IMG_PATH}" local-lvm
    qm set "${TEMPLATE_VMID}" --scsi0 local-lvm:vm-"${TEMPLATE_VMID}"-disk-0
    qm resize "${TEMPLATE_VMID}" scsi0 20G
    qm set "${TEMPLATE_VMID}" --boot order=scsi0
    qm set "${TEMPLATE_VMID}" --ide2 local-lvm:cloudinit
    qm set "${TEMPLATE_VMID}" --serial0 socket --vga serial0
    qm set "${TEMPLATE_VMID}" --ciuser gop
    qm template "${TEMPLATE_VMID}"
fi

date -u +"%Y-%m-%dT%H:%M:%SZ" > "${DONE_SENTINEL}"
