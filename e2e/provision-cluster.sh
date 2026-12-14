#!/usr/bin/env bash
# Provision the 5-VM E2E cluster (t-nas, t-ml-1..3, t-gates) inside the e2e container.
set -euo pipefail

ARTIFACTS_DIR="${ARTIFACTS_DIR:-artifacts}"
E2E_SSH_KEY="${E2E_SSH_KEY:-${ARTIFACTS_DIR}/e2e_id_ed25519}"
BACKUP_SFTP_KEY="${BACKUP_SFTP_KEY:-${ARTIFACTS_DIR}/backup_sftp_ed25519}"
PVE_JUMP_HOST="${E2E_JUMP_HOST:-root@127.0.0.1}"
PVE_SSH_PORT="${E2E_PVE_SSH_PORT:-2222}"
ADMIN_USER="${E2E_ADMIN_USER:-gop}"

IP_GATES="192.168.250.10"
IP_NAS="192.168.250.11"
IP_ML1="192.168.250.21"
IP_ML2="192.168.250.22"
IP_ML3="192.168.250.23"
ALL_VM_IPS=("${IP_GATES}" "${IP_NAS}" "${IP_ML1}" "${IP_ML2}" "${IP_ML3}")

PROXY_CMD="ssh -i ${E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p ${PVE_SSH_PORT} -W %h:%p ${PVE_JUMP_HOST}"
SSH_OPTS=(
    -i "${E2E_SSH_KEY}"
    -o BatchMode=yes
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout=5
    -o "ProxyCommand=${PROXY_CMD}"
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

if [ ! -f "${E2E_SSH_KEY}" ]; then
    echo "Missing E2E SSH key: ${E2E_SSH_KEY}" >&2
    exit 1
fi

if [ ! -f "${BACKUP_SFTP_KEY}" ]; then
    ssh-keygen -t ed25519 -N "" -f "${BACKUP_SFTP_KEY}" -C "mlgate-backup"
fi

echo "==> Waiting for SSH and cloud-init on all 5 E2E VMs..."
for ip in "${ALL_VM_IPS[@]}"; do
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

echo "==> Configuring apt-cacher-ng HTTP proxy on all 5 VMs..."
for ip in "${ALL_VM_IPS[@]}"; do
    ssh_vm "${ip}" "sudo tee /etc/apt/apt.conf.d/02proxy >/dev/null <<'EOF'
Acquire::http::Proxy \"http://10.0.2.2:3142\";
Acquire::https::Proxy \"DIRECT\";
EOF"
done

echo "==> Provisioning t-nas (${IP_NAS})..."
scp_to_vm "${BACKUP_SFTP_KEY}.pub" "${IP_NAS}" "/tmp/backup_sftp_ed25519.pub"
ssh_vm "${IP_NAS}" "bash -ceu '
    sudo hostnamectl set-hostname t-nas
    sudo DEBIAN_FRONTEND=noninteractive apt-get update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        nfs-kernel-server openssh-server restic

    sudo install -d -o root -g root -m 0755 /srv/nas
    sudo install -d -o root -g root -m 0755 /srv/nas/users
    sudo install -d -o root -g root -m 3775 /srv/nas/datasets
    sudo install -d -o root -g root -m 0700 /srv/nas/backup /srv/nas/backup/ml-gates

    if ! id mlgate-backup >/dev/null 2>&1; then
        sudo useradd -m -s /bin/bash mlgate-backup
    fi
    sudo install -d -o mlgate-backup -g mlgate-backup -m 0700 /srv/restic-remote /home/mlgate-backup/.ssh
    sudo chown -R mlgate-backup:mlgate-backup /srv/restic-remote
    sudo install -o mlgate-backup -g mlgate-backup -m 0600 /tmp/backup_sftp_ed25519.pub /home/mlgate-backup/.ssh/authorized_keys
    rm -f /tmp/backup_sftp_ed25519.pub

    sudo tee /etc/exports >/dev/null <<\"EXPORTS\"
/srv/nas 192.168.250.10(rw,sync,no_subtree_check,no_root_squash) 192.168.250.0/24(rw,sync,no_subtree_check,root_squash)
EXPORTS
    sudo systemctl enable --now nfs-server
    sudo exportfs -ra
    sudo exportfs -v

    if ! sudo test -f /srv/nas/backup/ml-gates/config; then
        sudo RESTIC_PASSWORD=e2e-restic-password restic -r /srv/nas/backup/ml-gates init
    fi
    if ! sudo test -f /srv/restic-remote/config; then
        sudo -u mlgate-backup RESTIC_PASSWORD=e2e-restic-password restic -r /srv/restic-remote init
    fi
'"

echo "==> Provisioning fake GPU binaries and kernel headers on t-ml-1..3..."
for ip in "${IP_ML1}" "${IP_ML2}" "${IP_ML3}"; do
    ssh_vm "${ip}" "bash -ceu '
        sudo DEBIAN_FRONTEND=noninteractive apt-get update
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \"linux-headers-\$(uname -r)\" \
            || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends linux-headers-cloud-amd64
    '"
done

for ip in "${IP_ML1}" "${IP_ML2}"; do
    scp_to_vm "e2e/fake-bin/nvidia-smi" "${ip}" "/tmp/nvidia-smi"
    ssh_vm "${ip}" "sudo install -m 0755 /tmp/nvidia-smi /usr/local/bin/nvidia-smi && rm -f /tmp/nvidia-smi"
done

ssh_vm "${IP_ML2}" "sudo mkdir -p /etc/mlgate && sudo tee /etc/mlgate/fake-nvidia.json >/dev/null <<'EOF'
{
  \"driver_version\": \"580.65.06\",
  \"gpus\": [
    {
      \"index\": 0,
      \"uuid\": \"GPU-00000000-0000-0000-0000-000000000000\",
      \"name\": \"NVIDIA GeForce RTX 4090\",
      \"utilization_gpu\": 12,
      \"memory_used_mib\": 1024,
      \"memory_total_mib\": 24576,
      \"temperature_c\": 42,
      \"power_draw_w\": 55.2
    }
  ],
  \"compute_apps\": []
}
EOF"

scp_to_vm "e2e/fake-bin/rocm-smi" "${IP_ML3}" "/tmp/rocm-smi"
ssh_vm "${IP_ML3}" "sudo install -m 0755 /tmp/rocm-smi /usr/local/bin/rocm-smi && rm -f /tmp/rocm-smi"

echo "==> Provisioning t-gates (${IP_GATES})..."
ssh_vm "${IP_GATES}" "bash -ceu '
    sudo hostnamectl set-hostname t-gates
    sudo DEBIAN_FRONTEND=noninteractive apt-get update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl git nfs-common openssh-client \
        prometheus prometheus-alertmanager prometheus-node-exporter python3 restic rsync
    sudo mkdir -p /opt/ml-gates
'"

rsync -a --delete \
    --rsync-path="sudo rsync" \
    -e "ssh -i ${E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ProxyCommand=${PROXY_CMD@Q}" \
    --exclude=".venv/" \
    --exclude="artifacts/" \
    --exclude=".pytest_cache/" \
    --exclude=".ruff_cache/" \
    --exclude="__pycache__/" \
    --exclude="e2e/.tofu/" \
    --exclude=".coverage" \
    --exclude="htmlcov/" \
    /workspace/ "${ADMIN_USER}@${IP_GATES}:/opt/ml-gates/"

scp_to_vm "${E2E_SSH_KEY}" "${IP_GATES}" "/tmp/e2e_id_ed25519"
scp_to_vm "${E2E_SSH_KEY}.pub" "${IP_GATES}" "/tmp/e2e_id_ed25519.pub"
scp_to_vm "${BACKUP_SFTP_KEY}" "${IP_GATES}" "/tmp/backup_sftp_ed25519"

ssh_vm "${IP_GATES}" "bash -ceu '
    sudo git config --system --add safe.directory /opt/ml-gates
    sudo git -C /opt/ml-gates config user.name \"E2E Test\"
    sudo git -C /opt/ml-gates config user.email \"e2e@example.invalid\"
    if [ -n \"\$(sudo git -C /opt/ml-gates status --porcelain)\" ]; then
        sudo git -C /opt/ml-gates add -A
        sudo git -C /opt/ml-gates commit -m \"e2e: snapshot synced workspace\"
    fi

    if ! command -v uv >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
    fi
    sudo UV_PROJECT_ENVIRONMENT=/opt/ml-gates/.venv UV_LINK_MODE=copy \
        uv sync --project /opt/ml-gates --frozen

    sudo mkdir -p /nas-admin
    if ! grep -q \"192.168.250.11:/srv/nas\" /etc/fstab; then
        echo \"192.168.250.11:/srv/nas /nas-admin nfs vers=3,_netdev 0 0\" | sudo tee -a /etc/fstab >/dev/null
    fi
    if ! mountpoint -q /nas-admin; then
        sudo mount -t nfs -o vers=3 192.168.250.11:/srv/nas /nas-admin
    fi

    sudo install -d -o root -g root -m 0700 /etc/ml-gates /etc/ml-gates/ssh /root/.ssh
    sudo install -o root -g root -m 0600 /tmp/e2e_id_ed25519 /etc/ml-gates/ssh/id_ed25519
    sudo install -o root -g root -m 0644 /tmp/e2e_id_ed25519.pub /etc/ml-gates/ssh/id_ed25519.pub
    sudo install -o root -g root -m 0600 /tmp/backup_sftp_ed25519 /etc/ml-gates/ssh/backup_sftp_ed25519
    rm -f /tmp/e2e_id_ed25519 /tmp/e2e_id_ed25519.pub /tmp/backup_sftp_ed25519

    ssh-keyscan -H 192.168.250.11 192.168.250.21 192.168.250.22 192.168.250.23 > /tmp/e2e_known_hosts
    sudo install -o root -g root -m 0644 /tmp/e2e_known_hosts /etc/ml-gates/ssh/known_hosts
    sudo install -o root -g root -m 0644 /tmp/e2e_known_hosts /root/.ssh/known_hosts
    rm -f /tmp/e2e_known_hosts

    sudo install -d -o root -g root -m 0755 /etc/prometheus/targets /etc/prometheus/rules /var/lib/prometheus/node-exporter
    if [ ! -f /etc/prometheus/targets/mlgate.json ]; then
        echo \"[]\" | sudo tee /etc/prometheus/targets/mlgate.json >/dev/null
    fi

    sudo tee /etc/prometheus/prometheus.yml >/dev/null <<\"PROM\"
global:
  scrape_interval: 5s
  evaluation_interval: 5s

rule_files:
  - \"/etc/prometheus/rules/*.yml\"

alerting:
  alertmanagers:
    - static_configs:
        - targets:
            - \"127.0.0.1:9093\"

scrape_configs:
  - job_name: \"node\"
    file_sd_configs:
      - files:
          - \"/etc/prometheus/targets/mlgate.json\"
        refresh_interval: 5s
  - job_name: \"ml-gates\"
    static_configs:
      - targets:
          - \"127.0.0.1:9100\"
        labels:
          machine: \"ml-gates\"
PROM

    sudo python3 - <<\"PY\"
from pathlib import Path
import re

p = Path(\"/etc/default/prometheus\")
text = p.read_text(encoding=\"utf-8\") if p.exists() else \"\"
m = re.search(r\"^ARGS=\\\"([^\\\"]*)\\\"\", text, flags=re.MULTILINE)
existing = m.group(1) if m else \"\"
if \"--web.enable-lifecycle\" not in existing:
    new_args = (existing + \" --web.enable-lifecycle\").strip()
    if m:
        text = re.sub(r\"^ARGS=\\\"[^\\\"]*\\\"\", f\"ARGS=\\\"{new_args}\\\"\", text, flags=re.MULTILINE)
    else:
        text = text.rstrip() + (\"\n\" if text else \"\") + f\"ARGS=\\\"{new_args}\\\"\n\"
    p.write_text(text, encoding=\"utf-8\")
PY

    sudo systemctl enable --now prometheus-node-exporter
    sudo systemctl enable --now prometheus
    sudo systemctl restart prometheus

    sudo tee /usr/local/bin/mlgate-alert-webhook.py >/dev/null <<\"WEBHOOK\"
#!/usr/bin/env python3
import http.server
import json
from pathlib import Path

LOG_PATH = Path(\"/var/log/mlgate-alert-webhook.jsonl\")

class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get(\"Content-Length\", \"0\"))
        body = self.rfile.read(length).decode(\"utf-8\", errors=\"replace\")
        try:
            line = json.dumps(json.loads(body), ensure_ascii=False)
        except ValueError:
            line = json.dumps({\"raw\": body})
        with LOG_PATH.open(\"a\", encoding=\"utf-8\") as fh:
            fh.write(line + \"\n\")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b\"{}\")

    def log_message(self, format: str, *args: object) -> None:
        pass

class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

if __name__ == \"__main__\":
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.touch(exist_ok=True)
    ReusableThreadingHTTPServer((\"127.0.0.1\", 19094), Handler).serve_forever()
WEBHOOK
    sudo chmod 0755 /usr/local/bin/mlgate-alert-webhook.py

    sudo tee /etc/systemd/system/mlgate-alert-webhook.service >/dev/null <<\"UNIT\"
[Unit]
Description=mlgate E2E Alertmanager webhook capture receiver
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/mlgate-alert-webhook.py
Restart=always
RestartSec=2s

[Install]
WantedBy=multi-user.target
UNIT

    sudo tee /etc/prometheus/alertmanager.yml >/dev/null <<\"AM\"
global:
  resolve_timeout: 30s

route:
  group_by: [\"alertname\", \"instance\"]
  group_wait: 5s
  group_interval: 10s
  repeat_interval: 1h
  receiver: \"e2e-webhook\"

receivers:
  - name: \"e2e-webhook\"
    webhook_configs:
      - url: \"http://127.0.0.1:19094/alerts\"
        send_resolved: true
AM

    sudo systemctl daemon-reload
    sudo systemctl enable --now mlgate-alert-webhook.service
    sudo systemctl enable --now prometheus-alertmanager
    sudo systemctl restart prometheus-alertmanager

    sudo tee /etc/ml-gates/test.env >/dev/null <<\"ENVFILE\"
ML_GATES_ENV=test
MLGATES_PATHS__NAS_ADMIN_ROOT=/nas-admin
MLGATES_PATHS__NAS_EXPORT=192.168.250.11:/srv/nas
MLGATES_PATHS__PROMETHEUS_TARGETS_PATH=/etc/prometheus/targets/mlgate.json
MLGATES_PATHS__PROMETHEUS_ALERTS_DIR=/etc/prometheus/rules
MLGATES_PATHS__BACKUP_TEXTFILE_PATH=/var/lib/prometheus/node-exporter/mlgate_backup.prom
MLGATES_PROMETHEUS__URL=http://127.0.0.1:9090
MLGATES_PROMETHEUS__RELOAD_URL=http://127.0.0.1:9090/-/reload
MLGATES_SSH__PRIVATE_KEY_PATH=/etc/ml-gates/ssh/id_ed25519
MLGATES_SSH__KNOWN_HOSTS_PATH=/etc/ml-gates/ssh/known_hosts
MLGATES_SSH__BACKUP_SFTP_KEY_PATH=/etc/ml-gates/ssh/backup_sftp_ed25519
MLGATES_BACKUP__LOCAL_REPO=/nas-admin/backup/ml-gates
MLGATES_BACKUP__REMOTE_REPO=sftp:mlgate-backup@192.168.250.11:/srv/restic-remote
RESTIC_PASSWORD=e2e-restic-password
ENVFILE
    sudo chmod 0600 /etc/ml-gates/test.env

    sudo tee /etc/systemd/system/ml-gates.service >/dev/null <<\"SVC\"
[Unit]
Description=ml-gates control plane (E2E test mode)
After=network-online.target prometheus.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/ml-gates
Environment=ML_GATES_ENV=test
EnvironmentFile=/etc/ml-gates/test.env
ExecStart=/opt/ml-gates/.venv/bin/ml-gates --env test
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVC
    sudo systemctl daemon-reload
'"

echo "==> Running mlgatectl machine sync & onboarding t-ml-1..3..."
ssh_vm "${IP_GATES}" "sudo bash -eu -s" <<'EOF'
set -a
source /etc/ml-gates/test.env
set +a
cd /opt/ml-gates
/opt/ml-gates/.venv/bin/mlgatectl --env test --json machine sync
for m in t-ml-1 t-ml-2 t-ml-3; do
    out=$(/opt/ml-gates/.venv/bin/mlgatectl --env test --json machine onboard "${m}")
    echo "${out}"
    python3 -c 'import json, sys; payload = next(json.loads(line) for line in reversed(sys.argv[1].splitlines()) if line.strip().startswith("{")); assert payload.get("ok") is True and payload["result"]["machine"]["state"] == "active", payload' "${out}"
done
EOF

echo "==> Starting ml-gates.service on t-gates..."
ssh_vm "${IP_GATES}" "sudo systemctl enable --now ml-gates.service && sudo systemctl is-active --quiet ml-gates.service"

echo "==> Pre-pulling alpine:latest on t-ml-1..."
ssh_vm "${IP_ML1}" "sudo docker pull alpine:latest"

echo "==> E2E cluster provisioning complete."
