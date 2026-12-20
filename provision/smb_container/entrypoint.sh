#!/usr/bin/env bash
set -euo pipefail

mkdir -p /srv/ml/users /srv/ml/datasets /var/lib/ml-smb /var/lib/ml-smb/ssh_host_keys /var/lib/samba/private /etc/samba /run/sshd /etc/ml-smb /root/.ssh
chmod 0755 /srv/ml/users
chmod 1777 /srv/ml/datasets
chmod 0700 /var/lib/ml-smb/ssh_host_keys
chmod 0755 /run/sshd
chmod 0700 /root/.ssh

if ! getent group mlusers >/dev/null 2>&1; then
    groupadd -g 19999 mlusers
fi

if [[ ! -f /etc/samba/smb.conf ]]; then
    cp /usr/local/share/ml-smb/smb.conf /etc/samba/smb.conf
fi

SSH_HOST_KEY_DIR="/var/lib/ml-smb/ssh_host_keys"
if ! ls "${SSH_HOST_KEY_DIR}"/ssh_host_*_key >/dev/null 2>&1; then
    if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
        ssh-keygen -A
    fi
    cp -a /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub "${SSH_HOST_KEY_DIR}/"
fi
cp -f "${SSH_HOST_KEY_DIR}"/ssh_host_*_key "${SSH_HOST_KEY_DIR}"/ssh_host_*_key.pub /etc/ssh/
chown root:root /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub
chmod 0600 /etc/ssh/ssh_host_*_key
chmod 0644 /etc/ssh/ssh_host_*_key.pub

{
    if [[ -f /etc/ml-smb/authorized_keys ]]; then
        cat /etc/ml-smb/authorized_keys
        printf '\n'
    fi
    if [[ -n "${ML_SMB_AUTHORIZED_KEYS:-}" ]]; then
        printf '%s\n' "${ML_SMB_AUTHORIZED_KEYS}"
    fi
} | awk 'NF && !seen[$0]++' > /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys
chown root:root /root/.ssh/authorized_keys

USERS_JSON="/var/lib/ml-smb/users.json"
if [[ -s "${USERS_JSON}" ]]; then
    python3 - "${USERS_JSON}" <<'PY'
import json
import os
import re
import subprocess
import sys
from pathlib import Path

users_path = Path(sys.argv[1])
data = json.loads(users_path.read_text(encoding="utf-8"))
if not isinstance(data, dict):
    raise SystemExit(f"Invalid users.json structure in {users_path}")

username_re = re.compile(r"^[a-z][a-z0-9_-]{1,20}$")

for username, entry in data.items():
    if not isinstance(username, str) or not username_re.match(username):
        raise SystemExit(f"Invalid username in {users_path}: {username!r}")
    if not isinstance(entry, dict):
        raise SystemExit(f"Invalid user entry for {username!r}")
    uid = entry.get("uid")
    secret = entry.get("secret")
    enabled = entry.get("enabled", True)
    if (
        not isinstance(uid, int)
        or isinstance(uid, bool)
        or uid < 1
        or not isinstance(secret, str)
        or not secret
        or not isinstance(enabled, bool)
    ):
        raise SystemExit(f"Malformed user record for {username!r}")

    if subprocess.run(["getent", "group", username], capture_output=True).returncode != 0:
        subprocess.run(["groupadd", "-g", str(uid), username], check=True)

    if subprocess.run(["id", "-u", username], capture_output=True).returncode != 0:
        subprocess.run(
            [
                "useradd",
                "-M",
                "-u",
                str(uid),
                "-g",
                str(uid),
                "-G",
                "mlusers",
                "-s",
                "/usr/sbin/nologin",
                username,
            ],
            check=True,
        )
    else:
        subprocess.run(["usermod", "-aG", "mlusers", username], check=True)

    subprocess.run(
        ["smbpasswd", "-s", "-a", username],
        input=f"{secret}\n{secret}\n",
        text=True,
        check=True,
    )

    if enabled:
        subprocess.run(["usermod", "-U", username], capture_output=True)
        subprocess.run(["smbpasswd", "-e", username], check=True)
    else:
        subprocess.run(["smbpasswd", "-d", username], check=True)
        subprocess.run(["usermod", "-L", username], check=True)

    user_dir = Path("/srv/ml/users") / username
    user_dir.mkdir(parents=True, exist_ok=True)
    os.chown(user_dir, uid, uid)
    os.chmod(user_dir, 0o700)
PY
fi

SSH_BIN="/usr/local/sbin/ml-smb-ctl"
SSH_PID_FILE="/run/ml-smb-ctl.pid"

"${SSH_BIN}" -t -o "PidFile=${SSH_PID_FILE}"

stop_requested=0
smbd_pid=""
sshd_supervisor_pid=""

supervise_ssh_daemon() {
    local child_pid=""
    local sleep_pid=""
    local rc=0

    trap '
        if [[ -n "${sleep_pid}" ]]; then
            kill -TERM "${sleep_pid}" 2>/dev/null || true
        fi
        if [[ -n "${child_pid}" ]]; then
            kill -TERM "${child_pid}" 2>/dev/null || true
            wait "${child_pid}" 2>/dev/null || true
        fi
        rm -f "${SSH_PID_FILE}"
        exit 0
    ' TERM INT

    while true; do
        rm -f "${SSH_PID_FILE}"
        "${SSH_BIN}" -D -e -o "PidFile=${SSH_PID_FILE}" &
        child_pid=$!
        set +e
        wait "${child_pid}"
        rc=$?
        set -e
        child_pid=""
        rm -f "${SSH_PID_FILE}"
        echo "[ml-smb] ml-smb-ctl exited with status ${rc}; restarting in 2s..." >&2
        sleep 2 &
        sleep_pid=$!
        set +e
        wait "${sleep_pid}"
        set -e
        sleep_pid=""
    done
}

shutdown() {
    stop_requested=1
    if [[ -n "${sshd_supervisor_pid}" ]]; then
        kill -TERM "${sshd_supervisor_pid}" 2>/dev/null || true
    fi
    if [[ -n "${smbd_pid}" ]]; then
        kill -TERM "${smbd_pid}" 2>/dev/null || true
    fi
}

trap shutdown TERM INT

supervise_ssh_daemon &
sshd_supervisor_pid=$!

smbd --foreground --no-process-group &
smbd_pid=$!

set +e
wait "${smbd_pid}"
smbd_rc=$?
if [[ "${stop_requested}" -eq 1 ]]; then
    wait "${smbd_pid}" 2>/dev/null
    smbd_rc=$?
fi
set -e

if [[ "${stop_requested}" -eq 0 ]]; then
    echo "[ml-smb] smbd exited unexpectedly with status ${smbd_rc}; stopping ml-smb-ctl..." >&2
fi
kill -TERM "${sshd_supervisor_pid}" 2>/dev/null || true
wait "${sshd_supervisor_pid}" 2>/dev/null || true
exit "${smbd_rc}"
