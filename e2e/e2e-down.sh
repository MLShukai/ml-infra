#!/usr/bin/env bash
# Collect E2E logs, gracefully stop the disposable PVE VM, and clean up overlay images.
set -euo pipefail

ARTIFACTS_DIR="${ARTIFACTS_DIR:-artifacts}"
PVE_OVERLAY_IMAGE="${PVE_OVERLAY_IMAGE:-${ARTIFACTS_DIR}/pve-e2e.qcow2}"
PVE_FAST_OVERLAY="${PVE_FAST_OVERLAY:-${PVE_OVERLAY_IMAGE%.qcow2}-fast.qcow2}"
PVE_HDD_OVERLAY="${PVE_HDD_OVERLAY:-${PVE_OVERLAY_IMAGE%.qcow2}-hdd.qcow2}"
PVE_PID_FILE="${PVE_PID_FILE:-${ARTIFACTS_DIR}/pve-e2e.pid}"
PVE_SSH_PORT="${PVE_SSH_PORT:-2222}"
E2E_SSH_KEY="${E2E_SSH_KEY:-${ARTIFACTS_DIR}/e2e_id_ed25519}"
TOFU_DIR="${TOFU_DIR:-e2e/tofu}"

mkdir -p "${ARTIFACTS_DIR}/logs"

if [ -f "${E2E_SSH_KEY}" ]; then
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
    scp -i "${E2E_SSH_KEY}" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 \
        -P "${PVE_SSH_PORT}" root@127.0.0.1:/var/log/syslog "${ARTIFACTS_DIR}/logs/pve-syslog.log" 2>/dev/null || true
    "${SSH_PVE[@]}" "journalctl -n 500 --no-pager" > "${ARTIFACTS_DIR}/logs/pve-journal.log" 2>/dev/null || true
    ssh -n -i "${E2E_SSH_KEY}" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 \
        -o "ProxyCommand=ssh -i ${E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p ${PVE_SSH_PORT} -W %h:%p root@127.0.0.1" \
        gop@192.168.250.10 "sudo journalctl -u ml-gate -u prometheus -u prometheus-alertmanager -u mlgate-alert-webhook -u pve-e2e-api-shim -u tailscale-e2e-stub -n 500 --no-pager" \
        > "${ARTIFACTS_DIR}/logs/t-gate-journal.log" 2>/dev/null || true
fi

if [ -f "${PVE_PID_FILE}" ]; then
    pid=$(cat "${PVE_PID_FILE}" 2>/dev/null || true)
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
        kill -TERM "${pid}" 2>/dev/null || true
        for _ in $(seq 1 20); do
            if ! kill -0 "${pid}" 2>/dev/null; then
                break
            fi
            sleep 1
        done
        if kill -0 "${pid}" 2>/dev/null; then
            kill -KILL "${pid}" 2>/dev/null || true
        fi
    fi
    rm -f "${PVE_PID_FILE}"
fi

rm -f "${PVE_OVERLAY_IMAGE}" "${PVE_FAST_OVERLAY}" "${PVE_HDD_OVERLAY}" \
    "${TOFU_DIR}/terraform.tfstate" "${TOFU_DIR}/terraform.tfstate.backup"
