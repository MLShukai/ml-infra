#!/usr/bin/env bash
# First-boot initialization script for the disposable Proxmox VE E2E host (pve-e2e-a).
set -euo pipefail

E2E_BRIDGE="vmbr1"
E2E_GW_CIDR="192.168.248.1/22"
E2E_GW_IP="192.168.248.1"
E2E_NODE_CIDR="192.168.250.20/22"
E2E_SUBNET="192.168.248.0/22"
INFRA_TEMPLATE_VMID=9900
DEBIAN_IMG_URL="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
DEBIAN_IMG_PATH="/var/lib/vz/template/iso/debian-13-generic-amd64.qcow2"
FAST_DISK="/dev/disk/by-id/virtio-mlgate-fast"
HDD_DISK="/dev/disk/by-id/virtio-mlgate-hdd"
TOKEN_ENV_FILE="/root/pve-e2e-token.env"
DONE_SENTINEL="/root/.e2e-first-boot-done"

# 0. Disable enterprise/ceph apt repositories and enable pve-no-subscription.
for src_file in /etc/apt/sources.list.d/pve-enterprise.list \
                /etc/apt/sources.list.d/pve-enterprise.sources \
                /etc/apt/sources.list.d/ceph.list \
                /etc/apt/sources.list.d/ceph.sources; do
    if [ -f "${src_file}" ]; then
        mv -f "${src_file}" "${src_file}.disabled"
    fi
done

CODENAME=$(awk -F= '/^VERSION_CODENAME=/{print $2}' /etc/os-release || echo "trixie")
echo "deb http://download.proxmox.com/debian/pve ${CODENAME} pve-no-subscription" \
    > /etc/apt/sources.list.d/pve-no-subscription.list

DEBIAN_FRONTEND=noninteractive apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    chrony dnsmasq libguestfs-tools prometheus-node-exporter python3

# 1. Configure isolated E2E bridge (192.168.248.0/22) with outbound NAT and prod isolation.
if ! grep -q "iface ${E2E_BRIDGE}" /etc/network/interfaces; then
    cat >> /etc/network/interfaces <<EOF

auto ${E2E_BRIDGE}
iface ${E2E_BRIDGE} inet static
    address ${E2E_GW_CIDR}
    bridge-ports none
    bridge-stp off
    bridge-fd 0
    post-up ip addr add ${E2E_NODE_CIDR} dev ${E2E_BRIDGE} 2>/dev/null || true
    post-up echo 1 > /proc/sys/net/ipv4/ip_forward
    post-up iptables -C FORWARD -s ${E2E_SUBNET} -d 192.168.200.0/22 -j DROP 2>/dev/null || iptables -I FORWARD 1 -s ${E2E_SUBNET} -d 192.168.200.0/22 -j DROP
    post-up iptables -C FORWARD -s ${E2E_SUBNET} -d 192.168.100.0/23 -j DROP 2>/dev/null || iptables -I FORWARD 1 -s ${E2E_SUBNET} -d 192.168.100.0/23 -j DROP
    post-up iptables -t nat -C POSTROUTING -s ${E2E_SUBNET} -o vmbr0 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s ${E2E_SUBNET} -o vmbr0 -j MASQUERADE
EOF
    ifup "${E2E_BRIDGE}"
fi

# Provide DNS resolution on gateway 192.168.248.1:53 for E2E VMs.
cat > /etc/dnsmasq.d/mlgate-e2e.conf <<EOF
interface=${E2E_BRIDGE}
listen-address=${E2E_GW_IP}
bind-interfaces
no-dhcp-interface=${E2E_BRIDGE}
EOF
systemctl enable --now dnsmasq
systemctl restart dnsmasq

# Cap ZFS ARC so nested QEMU VMs have sufficient memory on the 12 GiB host.
cat > /etc/modprobe.d/zfs.conf <<'EOF'
options zfs zfs_arc_max=1073741824
EOF

# Ensure PVE cluster filesystem and daemons are ready before pveum/pvesm/qm calls.
for _ in $(seq 1 30); do
    if pvesh get /version >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
pvesh get /version >/dev/null

# 2. Verify local-zfs and create virtual fast (ZFS) + hdd (LVM-thin) storage pools.
pvesm status --storage local-zfs >/dev/null

if [ -b "${FAST_DISK}" ]; then
    if ! zpool list -H -o name fast >/dev/null 2>&1; then
        zpool create -f -o ashift=12 fast "$(readlink -f "${FAST_DISK}")"
        zfs set compression=lz4 atime=off fast
    fi
    if ! pvesm status --storage fast >/dev/null 2>&1; then
        pvesm add zfspool fast --pool fast --content images,rootdir --sparse 1
    fi
fi

if [ -b "${HDD_DISK}" ]; then
    if ! lvs --noheadings -o lv_name hdd/hdd >/dev/null 2>&1; then
        REAL_HDD=$(readlink -f "${HDD_DISK}")
        pvcreate -ff -y "${REAL_HDD}"
        vgcreate hdd "${REAL_HDD}"
        lvcreate --type thin-pool -l 100%FREE -n hdd hdd
    fi
    if ! pvesm status --storage hdd >/dev/null 2>&1; then
        pvesm add lvmthin hdd --vgname hdd --thinpool hdd --content images,rootdir
    fi
fi

# 3. Pre-configure nested KVM, IOMMU, and VFIO settings so onboarding requires no reboot.
python3 - <<'PY'
from pathlib import Path
import re

cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8").lower()
iommu_flag = "intel_iommu=on" if "genuineintel" in cpuinfo else "amd_iommu=on"

cmdline_path = Path("/etc/kernel/cmdline")
grub_path = Path("/etc/default/grub")
if cmdline_path.exists():
    tokens = [
        t for t in cmdline_path.read_text(encoding="utf-8").strip().split()
        if t and not t.startswith(("intel_iommu=", "amd_iommu=", "iommu="))
    ]
    tokens.extend([iommu_flag, "iommu=pt"])
    cmdline_path.write_text(" ".join(tokens) + "\n", encoding="utf-8")
elif grub_path.exists():
    text = grub_path.read_text(encoding="utf-8")
    m = re.search(r'^(GRUB_CMDLINE_LINUX_DEFAULT=)(["\'])(.*?)\2(\s*)$', text, flags=re.MULTILINE)
    if m:
        tokens = [
            t for t in m.group(3).split()
            if t and not t.startswith(("intel_iommu=", "amd_iommu=", "iommu="))
        ]
        tokens.extend([iommu_flag, "iommu=pt"])
        repl = f'{m.group(1)}"{" ".join(tokens)}"{m.group(4)}'
        text = text[:m.start()] + repl + text[m.end():]
    else:
        text = text.rstrip() + f'\nGRUB_CMDLINE_LINUX_DEFAULT="{iommu_flag} iommu=pt"\n'
    grub_path.write_text(text, encoding="utf-8")

mod_path = Path("/etc/modules")
existing_mods = mod_path.read_text(encoding="utf-8").splitlines() if mod_path.exists() else []
present = {ln.strip().split("#", 1)[0].strip() for ln in existing_mods if ln.strip() and not ln.strip().startswith("#")}
for m in ("vfio", "vfio_iommu_type1", "vfio_pci"):
    if m not in present:
        existing_mods.append(m)
mod_path.write_text("\n".join(existing_mods) + "\n", encoding="utf-8")
PY

cat > /etc/modprobe.d/kvm-nested.conf <<'EOF'
options kvm_intel nested=1
options kvm_amd nested=1
EOF

cat > /etc/modprobe.d/mlgate-blacklist.conf <<'EOF'
# Managed by ml-gate node onboarding
blacklist nouveau
blacklist nvidia
blacklist nvidiafb
blacklist amdgpu
blacklist radeon
EOF

cat > /etc/modprobe.d/mlgate-vfio.conf <<'EOF'
# Managed by ml-gate node onboarding
softdep nouveau pre: vfio-pci
softdep nvidia pre: vfio-pci
softdep amdgpu pre: vfio-pci
softdep radeon pre: vfio-pci
EOF

if [ -f /etc/kernel/cmdline ]; then
    proxmox-boot-tool refresh || true
elif [ -f /etc/default/grub ]; then
    update-grub || true
fi
update-initramfs -u -k all

# E2E qm wrapper: strip --hostpci* on `qm set` so onboarding smoke test succeeds without physical GPUs.
cat > /usr/local/sbin/qm <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = "set" ]; then
    args=()
    skip_next=0
    for arg in "$@"; do
        if [ "${skip_next}" -eq 1 ]; then
            skip_next=0
            continue
        fi
        case "${arg}" in
            --hostpci[0-9]*)
                skip_next=1
                continue
                ;;
            *)
                args+=("${arg}")
                ;;
        esac
    done
    exec /usr/sbin/qm "${args[@]}"
fi
exec /usr/sbin/qm "$@"
EOF
chmod 0755 /usr/local/sbin/qm

# 4. Provision OpenTofu API user and token on Proxmox VE.
if ! pveum user list --output-format json | grep -q '"tofu@pve"'; then
    pveum user add tofu@pve --comment "E2E OpenTofu automation"
fi
pveum aclmod / -user tofu@pve -role Administrator
if [ ! -f "${TOKEN_ENV_FILE}" ]; then
    TOKEN_SECRET=$(pveum user token add tofu@pve e2e --privsep=0 --output-format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])')
    printf 'tofu@pve!e2e=%s\n' "${TOKEN_SECRET}" > "${TOKEN_ENV_FILE}"
    chmod 0600 "${TOKEN_ENV_FILE}"
fi

# 5. Cache Debian 13 (Trixie) Cloud Image and create infra template VM (ID 9900) on local-zfs.
mkdir -p "$(dirname "${DEBIAN_IMG_PATH}")"
if [ ! -s "${DEBIAN_IMG_PATH}" ]; then
    curl -fsSL "${DEBIAN_IMG_URL}" -o "${DEBIAN_IMG_PATH}.tmp"
    mv "${DEBIAN_IMG_PATH}.tmp" "${DEBIAN_IMG_PATH}"
fi

if ! qm status "${INFRA_TEMPLATE_VMID}" >/dev/null 2>&1; then
    WORK_IMG="/tmp/infra-9900.img"
    cp -f "${DEBIAN_IMG_PATH}" "${WORK_IMG}"
    virt-customize -a "${WORK_IMG}" \
        --install qemu-guest-agent,openssh-server,cloud-init \
        --run-command "systemctl enable qemu-guest-agent ssh || systemctl enable qemu-guest-agent sshd || true" \
        --run-command "cloud-init clean --logs || true" \
        --run-command "truncate -s 0 /etc/machine-id && rm -f /etc/ssh/ssh_host_*"

    /usr/sbin/qm create "${INFRA_TEMPLATE_VMID}" \
        --name e2e-infra-debian-13 \
        --memory 2048 \
        --cores 2 \
        --cpu host \
        --machine q35 \
        --bios ovmf \
        --scsihw virtio-scsi-single \
        --ostype l26 \
        --net0 "virtio,bridge=${E2E_BRIDGE}" \
        --serial0 socket \
        --vga serial0 \
        --agent enabled=1
    /usr/sbin/qm importdisk "${INFRA_TEMPLATE_VMID}" "${WORK_IMG}" local-zfs
    /usr/sbin/qm set "${INFRA_TEMPLATE_VMID}" \
        --scsi0 "local-zfs:vm-${INFRA_TEMPLATE_VMID}-disk-0,discard=on,iothread=1" \
        --efidisk0 local-zfs:1,efitype=4m,pre-enrolled-keys=0 \
        --ide2 local-zfs:cloudinit \
        --boot order=scsi0 \
        --ciuser gop
    /usr/sbin/qm template "${INFRA_TEMPLATE_VMID}"
    rm -f "${WORK_IMG}"
fi

date -u +"%Y-%m-%dT%H:%M:%SZ" > "${DONE_SENTINEL}"
