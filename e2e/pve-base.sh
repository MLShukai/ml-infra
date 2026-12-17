#!/usr/bin/env bash
# Build the disposable Proxmox VE base qcow2 images (Phase 1 install + Phase 2 first-boot).
set -euo pipefail

ARTIFACTS_DIR="${ARTIFACTS_DIR:-artifacts}"
PVE_ISO_URL="${PVE_ISO_URL:-https://enterprise.proxmox.com/iso/proxmox-ve_9.3-1.iso}"
PVE_SOURCE_ISO="${PVE_SOURCE_ISO:-${ARTIFACTS_DIR}/proxmox-ve-source.iso}"
PVE_ISO="${PVE_ISO:-${ARTIFACTS_DIR}/proxmox-ve-auto.iso}"
PVE_BASE_IMAGE="${PVE_BASE_IMAGE:-${ARTIFACTS_DIR}/pve-base.qcow2}"
PVE_FAST_BASE_IMAGE="${PVE_FAST_BASE_IMAGE:-${PVE_BASE_IMAGE%.qcow2}-fast.qcow2}"
PVE_HDD_BASE_IMAGE="${PVE_HDD_BASE_IMAGE:-${PVE_BASE_IMAGE%.qcow2}-hdd.qcow2}"
PVE_FIRSTBOOT_PID="${PVE_FIRSTBOOT_PID:-${ARTIFACTS_DIR}/pve-firstboot.pid}"
PVE_SSH_PORT="${PVE_SSH_PORT:-2222}"
E2E_SSH_KEY="${E2E_SSH_KEY:-${ARTIFACTS_DIR}/e2e_id_ed25519}"

mkdir -p "${ARTIFACTS_DIR}"
if [ ! -f "${E2E_SSH_KEY}" ]; then
    ssh-keygen -t ed25519 -N "" -f "${E2E_SSH_KEY}" -C "ml-infra-e2e"
fi
if [ ! -f "${PVE_SOURCE_ISO}" ]; then
    echo "==> Downloading Proxmox VE ISO from ${PVE_ISO_URL}..."
    curl -fSL --retry 3 -o "${PVE_SOURCE_ISO}.tmp" "${PVE_ISO_URL}"
    mv "${PVE_SOURCE_ISO}.tmp" "${PVE_SOURCE_ISO}"
fi

RENDERED_ANSWER=$(mktemp /tmp/pve-answer-XXXXXX.toml)
cleanup_pve_base() {
    rm -f "${RENDERED_ANSWER:-}"
    if [ -f "${PVE_FIRSTBOOT_PID}" ]; then
        local pid
        pid=$(cat "${PVE_FIRSTBOOT_PID}" 2>/dev/null || true)
        if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
            kill "${pid}" 2>/dev/null || true
            sleep 2
            kill -9 "${pid}" 2>/dev/null || true
        fi
        rm -f "${PVE_FIRSTBOOT_PID}"
    fi
}
trap cleanup_pve_base EXIT

ROOT_PW_HASH=$(openssl passwd -6 "e2e-pve-root")
PUB_KEY=$(cat "${E2E_SSH_KEY}.pub")
python3 - "${RENDERED_ANSWER}" "${ROOT_PW_HASH}" "${PUB_KEY}" <<'PY'
from pathlib import Path
import json
import re
import sys
import tomllib

out_path, pw_hash, pub_key = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
src = Path("e2e/answer.toml").read_text(encoding="utf-8")
replacement = (
    f"root-password-hashed = {json.dumps(pw_hash)}\n"
    f"root-ssh-keys = [{json.dumps(pub_key)}]"
)
updated, count = re.subn(
    r"^root-password-hashed\s*=.*$",
    lambda _m: replacement,
    src,
    count=1,
    flags=re.MULTILINE,
)
if count != 1:
    raise SystemExit("Failed to inject root-password-hashed into e2e/answer.toml")
tomllib.loads(updated)
out_path.write_text(updated, encoding="utf-8")
PY

rm -f "${PVE_ISO}"
proxmox-auto-install-assistant validate-answer "${RENDERED_ANSWER}"
proxmox-auto-install-assistant prepare-iso \
    --fetch-from iso \
    --answer-file "${RENDERED_ANSWER}" \
    --on-first-boot e2e/first-boot.sh \
    --output "${PVE_ISO}" \
    "${PVE_SOURCE_ISO}"

rm -f "${PVE_BASE_IMAGE}" "${PVE_FAST_BASE_IMAGE}" "${PVE_HDD_BASE_IMAGE}"
qemu-img create -f qcow2 "${PVE_BASE_IMAGE}" 100G
qemu-img create -f qcow2 "${PVE_FAST_BASE_IMAGE}" 20G
qemu-img create -f qcow2 "${PVE_HDD_BASE_IMAGE}" 20G

echo "==> Phase 1: Running automated Proxmox VE installation (ZFS root / local-zfs)..."
qemu-system-x86_64 \
    -enable-kvm -cpu host -smp 8 -m 12288 \
    -no-reboot \
    -drive "file=${PVE_BASE_IMAGE},if=none,id=drive-os,format=qcow2" \
    -device virtio-blk-pci,drive=drive-os,serial=mlgate-os \
    -drive "file=${PVE_FAST_BASE_IMAGE},if=none,id=drive-fast,format=qcow2" \
    -device virtio-blk-pci,drive=drive-fast,serial=mlgate-fast \
    -drive "file=${PVE_HDD_BASE_IMAGE},if=none,id=drive-hdd,format=qcow2" \
    -device virtio-blk-pci,drive=drive-hdd,serial=mlgate-hdd \
    -cdrom "${PVE_ISO}" -boot d \
    -netdev user,id=net0 \
    -device virtio-net-pci,netdev=net0 \
    -display none -serial mon:stdio </dev/null

echo "==> Phase 2: Booting pve-base for first-boot provisioning (fast + hdd + templates)..."
rm -f "${PVE_FIRSTBOOT_PID}" "${ARTIFACTS_DIR}/pve-firstboot-serial.log"
qemu-system-x86_64 \
    -enable-kvm -cpu host -smp 8 -m 12288 \
    -drive "file=${PVE_BASE_IMAGE},if=none,id=drive-os,format=qcow2" \
    -device virtio-blk-pci,drive=drive-os,serial=mlgate-os \
    -drive "file=${PVE_FAST_BASE_IMAGE},if=none,id=drive-fast,format=qcow2" \
    -device virtio-blk-pci,drive=drive-fast,serial=mlgate-fast \
    -drive "file=${PVE_HDD_BASE_IMAGE},if=none,id=drive-hdd,format=qcow2" \
    -device virtio-blk-pci,drive=drive-hdd,serial=mlgate-hdd \
    -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:${PVE_SSH_PORT}-:22" \
    -device virtio-net-pci,netdev=net0 \
    -serial "file:${ARTIFACTS_DIR}/pve-firstboot-serial.log" \
    -display none -daemonize -pidfile "${PVE_FIRSTBOOT_PID}" </dev/null

QEMU_PID=$(cat "${PVE_FIRSTBOOT_PID}")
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

first_boot_ok=0
for _ in $(seq 1 180); do
    if ! kill -0 "${QEMU_PID}" 2>/dev/null; then
        echo "QEMU exited unexpectedly during Phase 2 first-boot" >&2
        exit 1
    fi
    if "${SSH_PVE[@]}" "test -f /root/.e2e-first-boot-done" >/dev/null 2>&1; then
        first_boot_ok=1
        break
    fi
    if "${SSH_PVE[@]}" "systemctl is-failed --quiet proxmox-first-boot" >/dev/null 2>&1; then
        echo "proxmox-first-boot failed! Dumping journal:" >&2
        "${SSH_PVE[@]}" "journalctl -u proxmox-first-boot --no-pager" >&2 || true
        exit 1
    fi
    sleep 5
done

if [ "${first_boot_ok}" -ne 1 ]; then
    echo "Timed out waiting for /root/.e2e-first-boot-done" >&2
    "${SSH_PVE[@]}" "journalctl -u proxmox-first-boot --no-pager" >&2 || true
    exit 1
fi

echo "==> First-boot provisioning complete; powering off pve-base cleanly..."
"${SSH_PVE[@]}" "systemctl poweroff" >/dev/null 2>&1 || true
for _ in $(seq 1 60); do
    if ! kill -0 "${QEMU_PID}" 2>/dev/null; then
        break
    fi
    sleep 1
done
if kill -0 "${QEMU_PID}" 2>/dev/null; then
    kill "${QEMU_PID}" 2>/dev/null || true
    sleep 3
fi
rm -f "${PVE_FIRSTBOOT_PID}"
echo "==> Built ${PVE_BASE_IMAGE}, ${PVE_FAST_BASE_IMAGE}, and ${PVE_HDD_BASE_IMAGE} successfully."
