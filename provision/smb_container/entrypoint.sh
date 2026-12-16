#!/usr/bin/env bash
set -euo pipefail

mkdir -p /srv/ml/users /srv/ml/datasets /var/lib/ml-smb /var/lib/samba/private /etc/samba /run/sshd /etc/ml-smb /root/.ssh
chmod 0755 /srv/ml/users
chmod 1777 /srv/ml/datasets
chmod 0755 /run/sshd
chmod 0700 /root/.ssh

if ! getent group mlusers >/dev/null 2>&1; then
    groupadd -g 19999 mlusers
fi

if [[ ! -f /etc/samba/smb.conf ]]; then
    cp /usr/local/share/ml-smb/smb.conf /etc/samba/smb.conf
fi

if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
    ssh-keygen -A
fi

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

/usr/sbin/sshd
exec smbd --foreground --no-process-group
