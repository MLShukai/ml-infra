#!/usr/bin/env bash
# Provision E2E cluster: t-smb, Proxmox templates (9001/9011/9002), and t-gate (ml-gate).
set -euo pipefail

ARTIFACTS_DIR="${ARTIFACTS_DIR:-artifacts}"
E2E_SSH_KEY="${E2E_SSH_KEY:-${ARTIFACTS_DIR}/e2e_id_ed25519}"
BACKUP_SFTP_KEY="${BACKUP_SFTP_KEY:-${ARTIFACTS_DIR}/backup_sftp_ed25519}"
PVE_JUMP_HOST="${E2E_JUMP_HOST:-root@127.0.0.1}"
PVE_SSH_PORT="${E2E_PVE_SSH_PORT:-2222}"
ADMIN_USER="${E2E_ADMIN_USER:-gop}"

IP_GATE="192.168.250.10"
IP_SMB="192.168.250.11"
IP_PVE="192.168.250.20"
INFRA_VM_IPS=("${IP_GATE}" "${IP_SMB}")

PROXY_CMD="ssh -i ${E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p ${PVE_SSH_PORT} -W %h:%p ${PVE_JUMP_HOST}"
SSH_OPTS=(
    -i "${E2E_SSH_KEY}"
    -o BatchMode=yes
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout=5
    -o "ProxyCommand=${PROXY_CMD}"
)
SSH_PVE_OPTS=(
    -i "${E2E_SSH_KEY}"
    -o BatchMode=yes
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout=5
    -p "${PVE_SSH_PORT}"
)

ssh_vm() {
    local ip="$1"
    shift
    ssh "${SSH_OPTS[@]}" "${ADMIN_USER}@${ip}" "$@"
}

scp_to_vm() {
    local src="$1"
    local ip="$2"
    local dst="$3"
    scp "${SSH_OPTS[@]}" "${src}" "${ADMIN_USER}@${ip}:${dst}"
}

ssh_pve() {
    ssh "${SSH_PVE_OPTS[@]}" "${PVE_JUMP_HOST}" "$@"
}

scp_to_pve() {
    local src="$1"
    local dst="$2"
    scp -P "${PVE_SSH_PORT}" -i "${E2E_SSH_KEY}" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "${src}" "${PVE_JUMP_HOST}:${dst}"
}

if [ ! -f "${E2E_SSH_KEY}" ]; then
    echo "Missing E2E SSH key: ${E2E_SSH_KEY}" >&2
    exit 1
fi

if [ ! -f "${BACKUP_SFTP_KEY}" ]; then
    ssh-keygen -t ed25519 -N "" -f "${BACKUP_SFTP_KEY}" -C "mlgate-backup"
fi

echo "==> Waiting for SSH and cloud-init on t-gate and t-smb..."
for ip in "${INFRA_VM_IPS[@]}"; do
    ready=0
    for _ in $(seq 1 60); do
        if ssh_vm "${ip}" "sudo -n true" >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 5
    done
    if [ "${ready}" -ne 1 ]; then
        echo "Timed out waiting for SSH on ${ip}" >&2
        exit 1
    fi
    ssh_vm "${ip}" "sudo cloud-init status --wait >/dev/null 2>&1 || true"
done

echo "==> Configuring apt-cacher-ng HTTP proxy on t-gate and t-smb..."
for ip in "${INFRA_VM_IPS[@]}"; do
    ssh_vm "${ip}" "sudo tee /etc/apt/apt.conf.d/02proxy >/dev/null" <<'EOF'
Acquire::http::Proxy "http://10.0.2.2:3142";
Acquire::https::Proxy "DIRECT";
EOF
done

echo "==> Provisioning t-smb (${IP_SMB})..."
scp_to_vm "${E2E_SSH_KEY}.pub" "${IP_SMB}" "/tmp/e2e_root_ed25519.pub"
scp_to_vm "${BACKUP_SFTP_KEY}.pub" "${IP_SMB}" "/tmp/backup_sftp_ed25519.pub"
ssh_vm "${IP_SMB}" "bash -eu -s" <<'REMOTE_SMB_EOF'
sudo hostnamectl set-hostname t-smb
sudo DEBIAN_FRONTEND=noninteractive apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    openssh-server python3 restic samba

sudo install -d -o root -g root -m 0755 /srv/ml/users /var/lib/ml-smb /etc/ml-smb
sudo install -d -o root -g root -m 1777 /srv/ml/datasets
if ! getent group mlusers >/dev/null 2>&1; then
    sudo groupadd -g 19999 mlusers
fi

sudo install -d -o root -g root -m 0700 /root/.ssh
sudo install -o root -g root -m 0600 /tmp/e2e_root_ed25519.pub /root/.ssh/authorized_keys
rm -f /tmp/e2e_root_ed25519.pub

if ! id mlgate-backup >/dev/null 2>&1; then
    sudo useradd -m -s /bin/bash mlgate-backup
fi
sudo install -d -o mlgate-backup -g mlgate-backup -m 0700 /srv/restic-remote /home/mlgate-backup/.ssh
sudo chown -R mlgate-backup:mlgate-backup /srv/restic-remote
sudo install -o mlgate-backup -g mlgate-backup -m 0600 /tmp/backup_sftp_ed25519.pub /home/mlgate-backup/.ssh/authorized_keys
rm -f /tmp/backup_sftp_ed25519.pub

sudo tee /etc/samba/smb.conf >/dev/null <<'SMBCONF'
[global]
    workgroup = WORKGROUP
    server string = t-smb
    server role = standalone server
    server min protocol = SMB3
    security = user
    map to guest = never
    passdb backend = tdbsam
    unix extensions = no
    ea support = yes
    load printers = no
    printing = bsd
    printcap name = /dev/null
    disable spoolss = yes

[nas]
    path = /srv/ml/users/%U
    browsable = no
    read only = no
    valid users = %U
    force user = %U
    force group = %U
    create mask = 0600
    directory mask = 0700

[datasets]
    path = /srv/ml/datasets
    browsable = yes
    read only = no
    valid users = @mlusers, %U
    create mask = 0755
    force create mode = 0644
    directory mask = 0755
    force directory mode = 0755
SMBCONF

sudo systemctl enable --now smbd
sudo systemctl restart smbd

if ! sudo test -f /srv/restic-remote/config; then
    sudo -u mlgate-backup RESTIC_PASSWORD=e2e-restic-password restic -r /srv/restic-remote init
fi
REMOTE_SMB_EOF

echo "==> Pre-seeding E2E datacenter firewall allowlist (SLIRP + virtual gateway DNS)..."
ssh_pve "bash -eu -s" <<'REMOTE_PVE_FW_EOF'
mkdir -p /etc/pve/firewall
cat > /etc/pve/firewall/cluster.fw <<'FW'
[OPTIONS]
enable: 0

[RULES]
IN ACCEPT -source 10.0.2.0/24 -p tcp -dport 22 -log nolog # E2E QEMU SLIRP SSH
IN ACCEPT -source 10.0.2.0/24 -p tcp -dport 8006 -log nolog # E2E QEMU SLIRP API
IN ACCEPT -source 192.168.248.0/22 -dest 192.168.248.1 -p udp -dport 53 -log nolog # E2E gateway DNS
IN ACCEPT -source 192.168.248.0/22 -dest 192.168.248.1 -p tcp -dport 53 -log nolog # E2E gateway DNS
FW
REMOTE_PVE_FW_EOF

echo "==> Building Proxmox VM templates (9001, 9011, 9002) on pve-e2e-a..."
ssh_pve "mkdir -p /var/lib/mlgate-templates"
scp_to_pve "provision/node_onboard/mlgate-guest-init.sh" "/var/lib/mlgate-templates/mlgate-guest-init"
scp_to_pve "provision/node_onboard/mlgate-desktop-init.sh" "/var/lib/mlgate-templates/mlgate-desktop-init"
scp_to_pve "provision/node_onboard/mlgate-gpu-metrics.sh" "/var/lib/mlgate-templates/mlgate-gpu-metrics"
scp_to_pve "provision/node_onboard/mlgate-gpu-power-limit.sh" "/var/lib/mlgate-templates/mlgate-gpu-power-limit"
scp_to_pve "e2e/fake-bin/nvidia-smi" "/var/lib/mlgate-templates/nvidia-smi"
scp_to_pve "e2e/fake-bin/rocm-smi" "/var/lib/mlgate-templates/rocm-smi"

ssh_pve "bash -eu -s" <<'REMOTE_PVE_TPL_EOF'
STAGE=/var/lib/mlgate-templates
BASE_IMG=/var/lib/vz/template/iso/debian-13-generic-amd64.qcow2
chmod 0755 "${STAGE}/mlgate-guest-init" "${STAGE}/mlgate-desktop-init" \
    "${STAGE}/mlgate-gpu-metrics" "${STAGE}/mlgate-gpu-power-limit" \
    "${STAGE}/nvidia-smi" "${STAGE}/rocm-smi"

cat > "${STAGE}/99-mlgate-sshd.conf" <<'EOF'
# Managed by ml-gate node onboarding
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
EOF

cat > "${STAGE}/99-mlgate-cloud.cfg" <<'EOF'
#cloud-config
# Managed by ml-gate: cloud-init uses ciuser from Proxmox API instead
users: []
disable_root: true
ssh_deletekeys: false
EOF

cat > "${STAGE}/02proxy" <<'EOF'
Acquire::http::Proxy "http://10.0.2.2:3142";
Acquire::https::Proxy "DIRECT";
EOF

cat > "${STAGE}/mlgate-gpu-metrics.service" <<'EOF'
[Unit]
Description=ml-gate VM GPU metrics exporter
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mlgate-gpu-metrics
EOF

cat > "${STAGE}/mlgate-gpu-metrics.timer" <<'EOF'
[Unit]
Description=Run ml-gate VM GPU metrics exporter every minute

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF

cat > "${STAGE}/mlgate-gpu-power-limit.service" <<'EOF'
[Unit]
Description=Apply ml-gate GPU power limits
After=local-fs.target nvidia-persistenced.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mlgate-gpu-power-limit --apply

[Install]
WantedBy=multi-user.target
EOF

cat > "${STAGE}/nvidia-mlgate.conf" <<'EOF'
# Managed by ml-gate: allow non-admin GPU profiling inside tenant VMs
options nvidia NVreg_RestrictProfilingToAdminUsers=0
EOF

build_tpl() {
    local vmid="$1"
    local name="$2"
    local kind="$3"
    local work_img="${STAGE}/work-${vmid}.img"
    local custom_sh="${STAGE}/customize-${vmid}.sh"

    if /usr/sbin/qm config "${vmid}" >/dev/null 2>&1; then
        /usr/sbin/qm stop "${vmid}" >/dev/null 2>&1 || true
        /usr/sbin/qm destroy "${vmid}" --purge 1 --destroy-unreferenced-disks 1
    fi

    qemu-img create -f qcow2 "${work_img}" 10G
    virt-resize --expand /dev/sda1 "${BASE_IMG}" "${work_img}"

    cat > "${custom_sh}" <<'CUSTOM_COMMON_HEAD'
#!/bin/sh
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends qemu-guest-agent openssh-server cloud-init
systemctl enable qemu-guest-agent
systemctl enable ssh || systemctl enable sshd || true
CUSTOM_COMMON_HEAD

    cat >> "${custom_sh}" <<'CUSTOM_COMMON_BODY'
apt-get install -y --no-install-recommends ca-certificates curl git jq cifs-utils prometheus-node-exporter python3 docker.io busybox-static
install -d -m 0755 /var/lib/prometheus/node-exporter /opt
mkdir -p /tmp/bb-rootfs/bin
cp /bin/busybox /tmp/bb-rootfs/bin/busybox
for applet in sh echo cat touch ls test stat rm mkdir; do
    ln -s busybox "/tmp/bb-rootfs/bin/${applet}"
done
tar -C /tmp/bb-rootfs -cf /opt/mlgate-e2e-sh.tar .
rm -rf /tmp/bb-rootfs
cat > /etc/systemd/system/mlgate-e2e-docker-preload.service <<'DOCKERPRELOAD'
[Unit]
Description=Preload local e2e-busybox image into Docker
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'docker image inspect e2e-busybox:latest >/dev/null 2>&1 || docker import /opt/mlgate-e2e-sh.tar e2e-busybox:latest'

[Install]
WantedBy=multi-user.target
DOCKERPRELOAD
systemctl enable docker prometheus-node-exporter mlgate-gpu-metrics.timer mlgate-gpu-power-limit.service mlgate-e2e-docker-preload.service
CUSTOM_COMMON_BODY

    if [ "${kind}" = "desktop-nvidia" ]; then
        cat >> "${custom_sh}" <<'CUSTOM_DESKTOP'
apt-get install -y --no-install-recommends openssl
CUSTOM_DESKTOP
    fi

    cat >> "${custom_sh}" <<'CUSTOM_TAIL'
apt-get clean
rm -f /etc/apt/apt.conf.d/02proxy
cloud-init clean --logs || true
truncate -s 0 /etc/machine-id
rm -f /etc/ssh/ssh_host_*
CUSTOM_TAIL
    chmod 0755 "${custom_sh}"

    local vc_args=(
        -a "${work_img}"
        --copy-in "${STAGE}/02proxy:/etc/apt/apt.conf.d"
        --copy-in "${STAGE}/mlgate-guest-init:/usr/local/sbin"
        --copy-in "${STAGE}/mlgate-gpu-metrics:/usr/local/sbin"
        --copy-in "${STAGE}/mlgate-gpu-metrics.service:/etc/systemd/system"
        --copy-in "${STAGE}/mlgate-gpu-metrics.timer:/etc/systemd/system"
        --copy-in "${STAGE}/mlgate-gpu-power-limit:/usr/local/sbin"
        --copy-in "${STAGE}/mlgate-gpu-power-limit.service:/etc/systemd/system"
        --copy-in "${STAGE}/99-mlgate-cloud.cfg:/etc/cloud/cloud.cfg.d"
        --copy-in "${STAGE}/99-mlgate-sshd.conf:/etc/ssh/sshd_config.d"
    )
    case "${kind}" in
        default-nvidia)
            vc_args+=(
                --copy-in "${STAGE}/nvidia-smi:/usr/local/bin"
                --copy-in "${STAGE}/nvidia-mlgate.conf:/etc/modprobe.d"
            )
            ;;
        default-amd)
            vc_args+=(--copy-in "${STAGE}/rocm-smi:/usr/local/bin")
            ;;
        desktop-nvidia)
            vc_args+=(
                --copy-in "${STAGE}/nvidia-smi:/usr/local/bin"
                --copy-in "${STAGE}/nvidia-mlgate.conf:/etc/modprobe.d"
                --copy-in "${STAGE}/mlgate-desktop-init:/usr/local/sbin"
            )
            ;;
    esac
    vc_args+=(--run "${custom_sh}")

    virt-customize "${vc_args[@]}"
    /usr/sbin/qm create "${vmid}" --name "${name}" \
        --memory 2048 --cores 2 --cpu host --machine q35 --bios ovmf \
        --scsihw virtio-scsi-single \
        --net0 virtio,bridge=vmbr1,firewall=1 \
        --serial0 socket --vga serial0 --agent enabled=1
    /usr/sbin/qm importdisk "${vmid}" "${work_img}" local-zfs
    /usr/sbin/qm set "${vmid}" \
        --scsi0 "local-zfs:vm-${vmid}-disk-0,discard=on,iothread=1" \
        --efidisk0 local-zfs:1,efitype=4m,pre-enrolled-keys=0 \
        --ide2 local-zfs:cloudinit \
        --boot order=scsi0
    /usr/sbin/qm template "${vmid}"
    rm -f "${work_img}" "${custom_sh}"
}

build_tpl 9001 tpl-debian-default-nvidia default-nvidia
build_tpl 9011 tpl-debian-default-amd default-amd
build_tpl 9002 tpl-debian-desktop-nvidia desktop-nvidia
REMOTE_PVE_TPL_EOF

echo "==> Provisioning t-gate (${IP_GATE})..."
ssh_vm "${IP_GATE}" "bash -eu -s" <<'REMOTE_GATE_PKG_EOF'
sudo hostnamectl set-hostname t-gate
sudo DEBIAN_FRONTEND=noninteractive apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl git iptables openssh-client openssl \
    prometheus prometheus-alertmanager prometheus-node-exporter python3 restic rsync sqlite3
sudo mkdir -p /opt/ml-gate
REMOTE_GATE_PKG_EOF

rsync -a --delete \
    --rsync-path="sudo rsync" \
    -e "ssh -i ${E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ProxyCommand=${PROXY_CMD@Q}" \
    --exclude=".venv/" \
    --exclude="artifacts/" \
    --exclude=".pytest_cache/" \
    --exclude=".ruff_cache/" \
    --exclude="__pycache__/" \
    --exclude="e2e/.tofu/" \
    --exclude="e2e/tofu/.terraform/" \
    --exclude=".coverage" \
    --exclude="htmlcov/" \
    /workspace/ "${ADMIN_USER}@${IP_GATE}:/opt/ml-gate/"

scp_to_vm "${E2E_SSH_KEY}" "${IP_GATE}" "/tmp/e2e_id_ed25519"
scp_to_vm "${E2E_SSH_KEY}.pub" "${IP_GATE}" "/tmp/e2e_id_ed25519.pub"
scp_to_vm "${BACKUP_SFTP_KEY}" "${IP_GATE}" "/tmp/backup_sftp_ed25519"

ssh_vm "${IP_GATE}" "bash -eu -s" <<'REMOTE_GATE_CFG_EOF'
sudo git config --system --add safe.directory /opt/ml-gate
sudo git -C /opt/ml-gate config user.name "E2E Test"
sudo git -C /opt/ml-gate config user.email "e2e@example.invalid"
if [ -n "$(sudo git -C /opt/ml-gate status --porcelain)" ]; then
    sudo git -C /opt/ml-gate add -A
    sudo git -C /opt/ml-gate commit -m "e2e: snapshot synced workspace"
fi

if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
fi
sudo UV_PROJECT_ENVIRONMENT=/opt/ml-gate/.venv UV_LINK_MODE=copy \
    /usr/local/bin/uv sync --project /opt/ml-gate --frozen

sudo install -d -o root -g root -m 0700 /etc/ml-gate /etc/ml-gate/ssh /root/.ssh
sudo install -d -o root -g root -m 0755 /var/lib/ml-gate /var/lib/ml-gate/snapshot /var/lib/ml-gate/backup
sudo install -o root -g root -m 0600 /tmp/e2e_id_ed25519 /etc/ml-gate/ssh/id_ed25519
sudo install -o root -g root -m 0644 /tmp/e2e_id_ed25519.pub /etc/ml-gate/ssh/id_ed25519.pub
sudo install -o root -g root -m 0600 /tmp/backup_sftp_ed25519 /etc/ml-gate/ssh/backup_sftp_ed25519
rm -f /tmp/e2e_id_ed25519 /tmp/e2e_id_ed25519.pub /tmp/backup_sftp_ed25519

if ! sudo test -f /var/lib/ml-gate/backup/config; then
    sudo RESTIC_PASSWORD=e2e-restic-password restic -r /var/lib/ml-gate/backup init
fi

ssh-keyscan -H 192.168.250.11 192.168.250.20 > /tmp/e2e_known_hosts
sudo install -o root -g root -m 0644 /tmp/e2e_known_hosts /etc/ml-gate/ssh/known_hosts
sudo install -o root -g root -m 0644 /tmp/e2e_known_hosts /root/.ssh/known_hosts
rm -f /tmp/e2e_known_hosts

# E2E PVE API shim: expose 2 virtual RTX 4090 GPUs on /hardware/pci and virtualize hostpci*
# while forwarding all Proxmox REST calls to real pveproxy on 192.168.250.20:8006.
if ! id pve-shim >/dev/null 2>&1; then
    sudo useradd -r -s /usr/sbin/nologin pve-shim
fi
sudo install -d -o pve-shim -g pve-shim -m 0700 /etc/pve-e2e-shim /run/pve-e2e-shim
if [ ! -f /etc/pve-e2e-shim/pve-shim.key ]; then
    sudo openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
        -subj "/CN=192.168.250.20" \
        -keyout /etc/pve-e2e-shim/pve-shim.key \
        -out /etc/pve-e2e-shim/pve-shim.crt >/dev/null 2>&1
    sudo chown pve-shim:pve-shim /etc/pve-e2e-shim/pve-shim.key /etc/pve-e2e-shim/pve-shim.crt
    sudo chmod 0600 /etc/pve-e2e-shim/pve-shim.key
fi

sudo tee /usr/local/bin/pve-e2e-api-shim.py >/dev/null <<'SHIM'
#!/usr/bin/env python3
import http.server
import json
import re
import ssl
import threading
import urllib.error
import urllib.request
from pathlib import Path

UPSTREAM = "https://192.168.250.20:8006"
STATE_FILE = Path("/run/pve-e2e-shim/hostpci.json")
MAPPING_STATE_FILE = Path("/run/pve-e2e-shim/pci-mappings.json")
LOCK = threading.Lock()
VIRTUAL_GPUS = [
    {
        "id": "0000:81:00.0",
        "class": "0x030000",
        "vendor": "0x10de",
        "vendor_name": "NVIDIA Corporation",
        "device": "0x2684",
        "device_name": "AD102 [GeForce RTX 4090]",
        "iommugroup": 81,
    },
    {
        "id": "0000:82:00.0",
        "class": "0x030000",
        "vendor": "0x10de",
        "vendor_name": "NVIDIA Corporation",
        "device": "0x2684",
        "device_name": "AD102 [GeForce RTX 4090]",
        "iommugroup": 82,
    },
]
HOSTPCI_KEY_RE = re.compile(r"^hostpci\d+$")
CONFIG_PATH_RE = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/config$")
VM_PATH_RE = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)$")
PCI_PATH_RE = re.compile(r"^/api2/json/nodes/([^/]+)/hardware/pci$")
PCI_MAPPING_LIST_PATH = "/api2/json/cluster/mapping/pci"
PCI_MAPPING_ITEM_RE = re.compile(r"^/api2/json/cluster/mapping/pci/([^/]+)$")


def _load_state() -> dict[str, dict[str, str]]:
    if STATE_FILE.is_file():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_state(state: dict[str, dict[str, str]]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def _load_mappings() -> dict[str, dict[str, object]]:
    if MAPPING_STATE_FILE.is_file():
        return json.loads(MAPPING_STATE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_mappings(mappings: dict[str, dict[str, object]]) -> None:
    MAPPING_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    MAPPING_STATE_FILE.write_text(json.dumps(mappings), encoding="utf-8")


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    def _forward(self, method: str, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
        ctx = ssl._create_unverified_context()
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower()
            not in {
                "host",
                "content-length",
                "transfer-encoding",
                "connection",
                "accept-encoding",
            }
        }
        headers["Accept-Encoding"] = "identity"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        req = urllib.request.Request(UPSTREAM + self.path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=60) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read()

    def _send(self, status: int, resp_headers: dict[str, str], payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", resp_headers.get("Content-Type", "application/json"))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else None
        path_only = self.path.split("?", 1)[0]

        if path_only == PCI_MAPPING_LIST_PATH:
            if method == "GET":
                with LOCK:
                    items = list(_load_mappings().values())
                payload = json.dumps({"data": items}).encode("utf-8")
                self._send(200, {"Content-Type": "application/json"}, payload)
                return
            if method == "POST" and body:
                parsed = json.loads(body.decode("utf-8"))
                mid = str(parsed.get("id") or "").strip()
                if not mid:
                    self._send(400, {"Content-Type": "application/json"}, b'{"data": null}')
                    return
                with LOCK:
                    mappings = _load_mappings()
                    mappings[mid] = {
                        "id": mid,
                        "type": "pci",
                        "map": list(parsed.get("map") or []),
                        "description": str(parsed.get("description") or ""),
                    }
                    _save_mappings(mappings)
                self._send(200, {"Content-Type": "application/json"}, b'{"data": null}')
                return

        mapping_item_match = PCI_MAPPING_ITEM_RE.match(path_only)
        if mapping_item_match:
            mid = mapping_item_match.group(1)
            if method == "PUT" and body:
                parsed = json.loads(body.decode("utf-8"))
                with LOCK:
                    mappings = _load_mappings()
                    mappings[mid] = {
                        "id": mid,
                        "type": "pci",
                        "map": list(parsed.get("map") or []),
                        "description": str(parsed.get("description") or ""),
                    }
                    _save_mappings(mappings)
                self._send(200, {"Content-Type": "application/json"}, b'{"data": null}')
                return
            if method == "DELETE":
                with LOCK:
                    mappings = _load_mappings()
                    mappings.pop(mid, None)
                    _save_mappings(mappings)
                self._send(200, {"Content-Type": "application/json"}, b'{"data": null}')
                return

        if method == "GET" and PCI_PATH_RE.match(path_only):
            status, headers, raw = self._forward(method, body)
            if status == 200:
                doc = json.loads(raw.decode("utf-8"))
                data = doc.get("data", [])
                existing_ids = {d.get("id") for d in data if isinstance(d, dict)}
                for gpu in VIRTUAL_GPUS:
                    if gpu["id"] not in existing_ids:
                        data.append(gpu)
                doc["data"] = data
                raw = json.dumps(doc).encode("utf-8")
            self._send(status, headers, raw)
            return

        cfg_match = CONFIG_PATH_RE.match(path_only)
        if cfg_match:
            vmid = cfg_match.group(2)
            if method == "GET":
                status, headers, raw = self._forward(method, body)
                if status == 200:
                    doc = json.loads(raw.decode("utf-8"))
                    data = doc.get("data")
                    if isinstance(data, dict):
                        with LOCK:
                            saved = _load_state().get(vmid, {})
                        data.update(saved)
                        raw = json.dumps(doc).encode("utf-8")
                self._send(status, headers, raw)
                return

            if method in {"PUT", "POST"} and body:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    with LOCK:
                        state = _load_state()
                        vm_entry = dict(state.get(vmid, {}))
                        for key in list(parsed.keys()):
                            if HOSTPCI_KEY_RE.match(key):
                                vm_entry[key] = str(parsed.pop(key))
                        if "delete" in parsed and isinstance(parsed["delete"], str):
                            kept = []
                            for tok in parsed["delete"].split(","):
                                t = tok.strip()
                                if HOSTPCI_KEY_RE.match(t):
                                    vm_entry.pop(t, None)
                                elif t:
                                    kept.append(t)
                            if kept:
                                parsed["delete"] = ",".join(kept)
                            else:
                                parsed.pop("delete")
                        if vm_entry:
                            state[vmid] = vm_entry
                        else:
                            state.pop(vmid, None)
                        _save_state(state)
                    if not parsed:
                        self._send(200, {"Content-Type": "application/json"}, b'{"data": null}')
                        return
                    body = json.dumps(parsed).encode("utf-8")

        vm_match = VM_PATH_RE.match(path_only)
        if vm_match and method == "DELETE":
            vmid = vm_match.group(2)
            status, headers, raw = self._forward(method, body)
            if 200 <= status < 300:
                with LOCK:
                    state = _load_state()
                    state.pop(vmid, None)
                    _save_state(state)
            self._send(status, headers, raw)
            return

        status, headers, raw = self._forward(method, body)
        self._send(status, headers, raw)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    httpd = Server(("0.0.0.0", 18006), ProxyHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile="/etc/pve-e2e-shim/pve-shim.crt", keyfile="/etc/pve-e2e-shim/pve-shim.key")
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    httpd.serve_forever()
SHIM
sudo chmod 0755 /usr/local/bin/pve-e2e-api-shim.py

sudo tee /etc/systemd/system/pve-e2e-api-shim.service >/dev/null <<'SHIMUNIT'
[Unit]
Description=ml-gate E2E Proxmox virtual GPU API shim
After=network.target

[Service]
Type=simple
User=pve-shim
RuntimeDirectory=pve-e2e-shim
RuntimeDirectoryMode=0700
ExecStart=/usr/bin/python3 /usr/local/bin/pve-e2e-api-shim.py
Restart=always
RestartSec=2s

[Install]
WantedBy=multi-user.target
SHIMUNIT
sudo systemctl daemon-reload
sudo systemctl enable --now pve-e2e-api-shim.service

if ! sudo iptables -t nat -C OUTPUT -d 192.168.250.20 -p tcp --dport 8006 -m owner ! --uid-owner pve-shim -j REDIRECT --to-ports 18006 2>/dev/null; then
    sudo iptables -t nat -A OUTPUT -d 192.168.250.20 -p tcp --dport 8006 -m owner ! --uid-owner pve-shim -j REDIRECT --to-ports 18006
fi

sudo install -d -o root -g root -m 0755 /etc/prometheus/targets /etc/prometheus/rules /var/lib/prometheus/node-exporter
if [ ! -f /etc/prometheus/targets/pve_nodes.json ]; then
    echo "[]" | sudo tee /etc/prometheus/targets/pve_nodes.json >/dev/null
fi
if [ ! -f /etc/prometheus/targets/ml_vms.json ]; then
    echo "[]" | sudo tee /etc/prometheus/targets/ml_vms.json >/dev/null
fi

sudo tee /etc/prometheus/prometheus.yml >/dev/null <<'PROM'
global:
  scrape_interval: 5s
  evaluation_interval: 5s

rule_files:
  - "/etc/prometheus/rules/*.yml"

alerting:
  alertmanagers:
    - static_configs:
        - targets:
            - "127.0.0.1:9093"

scrape_configs:
  - job_name: "pve_node"
    file_sd_configs:
      - files:
          - "/etc/prometheus/targets/pve_nodes.json"
        refresh_interval: 5s
  - job_name: "ml_vm"
    file_sd_configs:
      - files:
          - "/etc/prometheus/targets/ml_vms.json"
        refresh_interval: 5s
  - job_name: "ml-gate"
    honor_labels: true
    static_configs:
      - targets:
          - "127.0.0.1:9100"
        labels:
          node: "ml-gate"
PROM

sudo python3 - <<'PY'
from pathlib import Path
import re

p = Path("/etc/default/prometheus")
text = p.read_text(encoding="utf-8") if p.exists() else ""
m = re.search(r'^ARGS="([^"]*)"', text, flags=re.MULTILINE)
existing = m.group(1) if m else ""
if "--web.enable-lifecycle" not in existing:
    new_args = (existing + " --web.enable-lifecycle").strip()
    if m:
        text = re.sub(r'^ARGS="[^"]*"', f'ARGS="{new_args}"', text, flags=re.MULTILINE)
    else:
        text = text.rstrip() + ("\n" if text else "") + f'ARGS="{new_args}"\n'
    p.write_text(text, encoding="utf-8")
PY

sudo tee /etc/default/prometheus-node-exporter >/dev/null <<'NE'
ARGS="--collector.textfile.directory=/var/lib/prometheus/node-exporter"
NE

sudo systemctl enable --now prometheus-node-exporter prometheus
sudo systemctl restart prometheus-node-exporter prometheus

sudo tee /usr/local/bin/mlgate-alert-webhook.py >/dev/null <<'WEBHOOK'
#!/usr/bin/env python3
import http.server
import json
from pathlib import Path

LOG_PATH = Path("/var/log/mlgate-alert-webhook.jsonl")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            line = json.dumps(json.loads(body), ensure_ascii=False)
        except ValueError:
            line = json.dumps({"raw": body})
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        pass


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.touch(exist_ok=True)
    ReusableThreadingHTTPServer(("127.0.0.1", 19094), Handler).serve_forever()
WEBHOOK
sudo chmod 0755 /usr/local/bin/mlgate-alert-webhook.py

sudo tee /etc/systemd/system/mlgate-alert-webhook.service >/dev/null <<'UNIT'
[Unit]
Description=ml-gate E2E Alertmanager webhook capture receiver
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/mlgate-alert-webhook.py
Restart=always
RestartSec=2s

[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/prometheus/alertmanager.yml >/dev/null <<'AM'
global:
  resolve_timeout: 30s

route:
  group_by: ["alertname", "instance"]
  group_wait: 5s
  group_interval: 10s
  repeat_interval: 1h
  receiver: "e2e-webhook"

receivers:
  - name: "e2e-webhook"
    webhook_configs:
      - url: "http://127.0.0.1:19094/alerts"
        send_resolved: true
AM

sudo systemctl daemon-reload
sudo systemctl enable --now mlgate-alert-webhook.service prometheus-alertmanager
sudo systemctl restart prometheus-alertmanager

# Local Tailscale API v2 stub for isolated E2E (OAuth token, user-invites, ACL ETag CAS)
sudo tee /usr/local/bin/tailscale-e2e-stub.py >/dev/null <<'TSSTUB'
#!/usr/bin/env python3
import http.server
import json
import re
import threading
import urllib.parse

LOCK = threading.Lock()
EXPECTED_TOKEN = "e2e-ts-token"
EXPECTED_CLIENT_ID = "e2e-client"
EXPECTED_CLIENT_SECRET = "e2e-secret"
STATE: dict[str, object] = {
    "etag_seq": 1,
    "policy": {
        "groups": {},
        "acls": [],
    },
    "invites": [],
}

INVITE_RE = re.compile(r"^/api/v2/tailnet/([^/]+)/user-invites$")
ACL_RE = re.compile(r"^/api/v2/tailnet/([^/]+)/acl$")


class TailscaleHandler(http.server.BaseHTTPRequestHandler):
    def _send_json(
        self,
        status: int,
        payload: object,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {EXPECTED_TOKEN}":
            self._send_json(401, {"message": "invalid bearer token"})
            return False
        return True

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if ACL_RE.match(path):
            if not self._check_auth():
                return
            with LOCK:
                etag = f'"e2e-{STATE["etag_seq"]}"'
                policy = json.loads(json.dumps(STATE["policy"]))
            self._send_json(200, policy, extra_headers={"ETag": etag})
            return
        self._send_json(404, {"message": "not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""

        if path == "/api/v2/oauth/token":
            form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
            cid = (form.get("client_id") or [""])[0]
            csec = (form.get("client_secret") or [""])[0]
            if cid != EXPECTED_CLIENT_ID or csec != EXPECTED_CLIENT_SECRET:
                self._send_json(401, {"message": "invalid client credentials"})
                return
            self._send_json(
                200,
                {
                    "access_token": EXPECTED_TOKEN,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "all",
                },
            )
            return

        if INVITE_RE.match(path):
            if not self._check_auth():
                return
            items = json.loads(raw_body.decode("utf-8") or "[]")
            out = []
            with LOCK:
                invites = STATE["invites"]
                assert isinstance(invites, list)
                for idx, entry in enumerate(items if isinstance(items, list) else []):
                    email = entry.get("email", "") if isinstance(entry, dict) else ""
                    rec = {
                        "id": f"inv-{len(invites) + idx + 1}",
                        "email": email,
                        "inviteUrl": f"https://login.tailscale.com/invite/e2e-{len(invites) + idx + 1}",
                        "accepted": False,
                    }
                    invites.append(rec)
                    out.append(rec)
            self._send_json(200, out)
            return

        if ACL_RE.match(path):
            if not self._check_auth():
                return
            new_policy = json.loads(raw_body.decode("utf-8") or "{}")
            if not isinstance(new_policy, dict):
                self._send_json(400, {"message": "ACL body must be object"})
                return
            if_match = self.headers.get("If-Match")
            with LOCK:
                cur_etag = f'"e2e-{STATE["etag_seq"]}"'
                if if_match and if_match != cur_etag:
                    self._send_json(412, {"message": "Precondition Failed"})
                    return
                STATE["policy"] = new_policy
                STATE["etag_seq"] = int(STATE["etag_seq"]) + 1  # type: ignore[arg-type]
                next_etag = f'"e2e-{STATE["etag_seq"]}"'
            self._send_json(200, new_policy, extra_headers={"ETag": next_etag})
            return

        self._send_json(404, {"message": "not found"})

    def log_message(self, format: str, *args: object) -> None:
        pass


class ReusableServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    ReusableServer(("127.0.0.1", 8890), TailscaleHandler).serve_forever()
TSSTUB
sudo chmod 0755 /usr/local/bin/tailscale-e2e-stub.py

sudo tee /etc/systemd/system/tailscale-e2e-stub.service >/dev/null <<'TSUNIT'
[Unit]
Description=ml-gate E2E Tailscale API v2 stub
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/tailscale-e2e-stub.py
Restart=always
RestartSec=2s

[Install]
WantedBy=multi-user.target
TSUNIT
sudo systemctl daemon-reload
sudo systemctl enable --now tailscale-e2e-stub.service

sudo tee /etc/ml-gate/test.env >/dev/null <<'ENVFILE'
ML_GATE_ENV=test
MLGATE_PATHS__REGISTRY_DB=/var/lib/ml-gate/registry.db
MLGATE_PATHS__MACHINES_YAML=/opt/ml-gate/e2e/machines.test.yaml
MLGATE_PATHS__ALERTS_DIR=/opt/ml-gate/alerts
MLGATE_PATHS__GIT_REPO_DIR=/opt/ml-gate
MLGATE_PATHS__PROMETHEUS_NODE_TARGETS_PATH=/etc/prometheus/targets/pve_nodes.json
MLGATE_PATHS__PROMETHEUS_VM_TARGETS_PATH=/etc/prometheus/targets/ml_vms.json
MLGATE_PATHS__PROMETHEUS_ALERTS_DIR=/etc/prometheus/rules
MLGATE_PATHS__STORAGE_TEXTFILE_PATH=/var/lib/prometheus/node-exporter/mlgate_node_storage.prom
MLGATE_PATHS__BACKUP_TEXTFILE_PATH=/var/lib/prometheus/node-exporter/mlgate_backup.prom
MLGATE_PATHS__SNAPSHOT_DIR=/var/lib/ml-gate/snapshot
MLGATE_PATHS__PVE_TOKENS_FILE=/etc/ml-gate/pve-tokens.json
MLGATE_PATHS__SMB_USERS_FILE=/etc/ml-gate/smb-users.json
MLGATE_SMB__HOST=192.168.250.11
MLGATE_PROMETHEUS__URL=http://127.0.0.1:9090
MLGATE_PROMETHEUS__RELOAD_URL=http://127.0.0.1:9090/-/reload
MLGATE_TAILSCALE__API_BASE_URL=http://127.0.0.1:8890
MLGATE_SSH__PRIVATE_KEY_PATH=/etc/ml-gate/ssh/id_ed25519
MLGATE_SSH__KNOWN_HOSTS_PATH=/etc/ml-gate/ssh/known_hosts
MLGATE_SSH__BACKUP_SFTP_KEY_PATH=/etc/ml-gate/ssh/backup_sftp_ed25519
MLGATE_BACKUP__LOCAL_REPO=/var/lib/ml-gate/backup
MLGATE_BACKUP__REMOTE_REPO=sftp:mlgate-backup@192.168.250.11:/srv/restic-remote
MLGATE_NETWORK__ML_GATE_IP=192.168.250.10
MLGATE_NETWORK__SMB_IP=192.168.250.11
MLGATE_NETWORK__GATEWAY_IP=192.168.248.1
MLGATE_NETWORK__VM_SUBNET_CIDR=192.168.248.0/22
MLGATE_NETWORK__VM_IP_RANGE_START=192.168.249.1
MLGATE_NETWORK__VM_IP_RANGE_END=192.168.249.254
TS_OAUTH_CLIENT_ID=e2e-client
TS_OAUTH_CLIENT_SECRET=e2e-secret
RESTIC_PASSWORD=e2e-restic-password
ENVFILE
sudo chmod 0600 /etc/ml-gate/test.env

sudo tee /etc/systemd/system/ml-gate.service >/dev/null <<'SVC'
[Unit]
Description=ml-gate control plane (E2E test mode)
After=network-online.target prometheus.service pve-e2e-api-shim.service tailscale-e2e-stub.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/ml-gate
Environment=ML_GATE_ENV=test
EnvironmentFile=/etc/ml-gate/test.env
ExecStart=/opt/ml-gate/.venv/bin/ml-gate --env test
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVC
sudo systemctl daemon-reload
REMOTE_GATE_CFG_EOF

echo "==> Running mlgatectl node sync & onboarding pve-e2e-a..."
ssh_vm "${IP_GATE}" "sudo bash -eu -s" <<'EOF'
set -a
source /etc/ml-gate/test.env
set +a
cd /opt/ml-gate
/opt/ml-gate/.venv/bin/mlgatectl --env test --json node sync
out=$(/opt/ml-gate/.venv/bin/mlgatectl --env test --json node onboard pve-e2e-a || true)
echo "${out}"
python3 -c 'import json, sys; payload = next(json.loads(line) for line in reversed(sys.argv[1].splitlines()) if line.strip().startswith("{")); assert payload.get("ok") is True and payload["result"]["node"]["state"] == "active", payload' "${out}"
EOF

echo "==> Starting ml-gate.service on t-gate..."
ssh_vm "${IP_GATE}" "sudo systemctl enable --now ml-gate.service && sudo systemctl is-active --quiet ml-gate.service"

for _ in $(seq 1 15); do
    if ssh_vm "${IP_GATE}" "curl -sf http://127.0.0.1:8880/healthz >/dev/null"; then
        break
    fi
    sleep 1
done
ssh_vm "${IP_GATE}" "curl -sf http://127.0.0.1:8880/healthz"

echo "==> E2E cluster provisioning complete."
