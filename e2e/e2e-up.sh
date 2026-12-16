#!/usr/bin/env bash
# Boot disposable Proxmox VE overlay VM, deploy t-gate & t-smb via OpenTofu, and provision cluster.
set -euo pipefail

ARTIFACTS_DIR="${ARTIFACTS_DIR:-artifacts}"
PVE_BASE_IMAGE="${PVE_BASE_IMAGE:-${ARTIFACTS_DIR}/pve-base.qcow2}"
PVE_FAST_BASE_IMAGE="${PVE_FAST_BASE_IMAGE:-${PVE_BASE_IMAGE%.qcow2}-fast.qcow2}"
PVE_HDD_BASE_IMAGE="${PVE_HDD_BASE_IMAGE:-${PVE_BASE_IMAGE%.qcow2}-hdd.qcow2}"
PVE_OVERLAY_IMAGE="${PVE_OVERLAY_IMAGE:-${ARTIFACTS_DIR}/pve-e2e.qcow2}"
PVE_FAST_OVERLAY="${PVE_FAST_OVERLAY:-${PVE_OVERLAY_IMAGE%.qcow2}-fast.qcow2}"
PVE_HDD_OVERLAY="${PVE_HDD_OVERLAY:-${PVE_OVERLAY_IMAGE%.qcow2}-hdd.qcow2}"
PVE_PID_FILE="${PVE_PID_FILE:-${ARTIFACTS_DIR}/pve-e2e.pid}"
PVE_API_URL="${PVE_API_URL:-https://127.0.0.1:8006/api2/json/version}"
PVE_SSH_PORT="${PVE_SSH_PORT:-2222}"
E2E_SSH_KEY="${E2E_SSH_KEY:-${ARTIFACTS_DIR}/e2e_id_ed25519}"
TOFU_DIR="${TOFU_DIR:-e2e/tofu}"

test -f "${PVE_BASE_IMAGE}" || { echo "Run 'just pve-base' first to create ${PVE_BASE_IMAGE}" >&2; exit 1; }
test -f "${PVE_FAST_BASE_IMAGE}" || { echo "Run 'just pve-base' first to create ${PVE_FAST_BASE_IMAGE}" >&2; exit 1; }
test -f "${PVE_HDD_BASE_IMAGE}" || { echo "Run 'just pve-base' first to create ${PVE_HDD_BASE_IMAGE}" >&2; exit 1; }
test -f "${E2E_SSH_KEY}" || { echo "Run 'just pve-base' first to create ${E2E_SSH_KEY}" >&2; exit 1; }

mkdir -p "${ARTIFACTS_DIR}"
echo "==> Syncing Python virtualenv inside e2e container..."
uv sync --frozen

echo "==> Ensuring apt-cacher-ng is running on port 3142..."
mkdir -p /var/cache/apt-cacher-ng /var/log/apt-cacher-ng /run/apt-cacher-ng
chown -R apt-cacher-ng:apt-cacher-ng /var/cache/apt-cacher-ng /var/log/apt-cacher-ng /run/apt-cacher-ng
if ! pgrep -x apt-cacher-ng >/dev/null 2>&1; then
    su -s /bin/sh apt-cacher-ng -c "/usr/sbin/apt-cacher-ng -c /etc/apt-cacher-ng PidFile=/run/apt-cacher-ng/pid"
fi
for _ in $(seq 1 15); do
    if curl -sf http://127.0.0.1:3142/acng-report.html >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
curl -sf http://127.0.0.1:3142/acng-report.html >/dev/null

if [ -f "${PVE_PID_FILE}" ]; then
    old_pid=$(cat "${PVE_PID_FILE}" 2>/dev/null || true)
    if [ -n "${old_pid}" ] && kill -0 "${old_pid}" 2>/dev/null; then
        kill "${old_pid}" 2>/dev/null || true
        sleep 2
    fi
    rm -f "${PVE_PID_FILE}"
fi

rm -f "${PVE_OVERLAY_IMAGE}" "${PVE_FAST_OVERLAY}" "${PVE_HDD_OVERLAY}" \
    "${TOFU_DIR}/terraform.tfstate" "${TOFU_DIR}/terraform.tfstate.backup"
qemu-img create -f qcow2 -b "$(basename "${PVE_BASE_IMAGE}")" -F qcow2 "${PVE_OVERLAY_IMAGE}"
qemu-img create -f qcow2 -b "$(basename "${PVE_FAST_BASE_IMAGE}")" -F qcow2 "${PVE_FAST_OVERLAY}"
qemu-img create -f qcow2 -b "$(basename "${PVE_HDD_BASE_IMAGE}")" -F qcow2 "${PVE_HDD_OVERLAY}"

echo "==> Booting disposable PVE overlay VM (local-zfs + fast + hdd)..."
qemu-system-x86_64 \
    -enable-kvm -cpu host -smp 8 -m 12288 \
    -drive "file=${PVE_OVERLAY_IMAGE},if=none,id=drive-os,format=qcow2" \
    -device virtio-blk-pci,drive=drive-os,serial=mlgate-os \
    -drive "file=${PVE_FAST_OVERLAY},if=none,id=drive-fast,format=qcow2" \
    -device virtio-blk-pci,drive=drive-fast,serial=mlgate-fast \
    -drive "file=${PVE_HDD_OVERLAY},if=none,id=drive-hdd,format=qcow2" \
    -device virtio-blk-pci,drive=drive-hdd,serial=mlgate-hdd \
    -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:8006-:8006,hostfwd=tcp:127.0.0.1:${PVE_SSH_PORT}-:22" \
    -device virtio-net-pci,netdev=net0 \
    -display none -daemonize -pidfile "${PVE_PID_FILE}" </dev/null

SSH_PVE=(
    ssh -n
    -i "${E2E_SSH_KEY}"
    -o BatchMode=yes
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout=5
    -p "${PVE_SSH_PORT}"
    root@127.0.0.1
)

echo "==> Waiting for Proxmox VE API and SSH..."
ready=0
for _ in $(seq 1 90); do
    api_code=$(curl -sk -o /dev/null -w '%{http_code}' "${PVE_API_URL}" || true)
    if { [ "${api_code}" = "200" ] || [ "${api_code}" = "401" ]; } \
        && "${SSH_PVE[@]}" "pvesh get /version >/dev/null 2>&1 && qm status 9900 >/dev/null 2>&1"; then
        ready=1
        break
    fi
    sleep 2
done
if [ "${ready}" -ne 1 ]; then
    echo "Timed out waiting for Proxmox VE API/SSH" >&2
    exit 1
fi

PVE_TOKEN=$("${SSH_PVE[@]}" "cat /root/pve-e2e-token.env")
PUB_KEY=$(cat "${E2E_SSH_KEY}.pub")
TF_VAR_proxmox_api_token="${PVE_TOKEN}" \
TF_VAR_ssh_public_key="${PUB_KEY}" \
    tofu -chdir="${TOFU_DIR}" init -input=false
TF_VAR_proxmox_api_token="${PVE_TOKEN}" \
TF_VAR_ssh_public_key="${PUB_KEY}" \
    tofu -chdir="${TOFU_DIR}" apply -auto-approve

ARTIFACTS_DIR="${ARTIFACTS_DIR}" \
E2E_SSH_KEY="${E2E_SSH_KEY}" \
E2E_PVE_SSH_PORT="${PVE_SSH_PORT}" \
    bash e2e/provision-cluster.sh
