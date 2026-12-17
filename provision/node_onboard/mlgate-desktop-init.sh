#!/usr/bin/env bash
set -euo pipefail

# Configure headless GNOME Wayland, GDM autologin, grdctl RDP, and Sunshine
# temporary credentials inside a desktop VM via QEMU Guest Agent:
#   /usr/local/sbin/mlgate-desktop-init --json-stdin

if [[ "${1:-}" != "--json-stdin" ]]; then
    echo "Usage: $0 --json-stdin" >&2
    exit 2
fi

TMP_DIR="$(mktemp -d /run/mlgate-desktop-init.XXXXXX)"
chmod 0700 "$TMP_DIR"
cleanup() {
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

PASS_FILE="${TMP_DIR}/password"
USER_FILE="${TMP_DIR}/username"

exec 3<&0
python3 - "$USER_FILE" "$PASS_FILE" <<'PYEOF'
import json
import os
import re
import sys
from pathlib import Path

user_file = Path(sys.argv[1])
pass_file = Path(sys.argv[2])

with os.fdopen(3, "r", encoding="utf-8") as stdin_fh:
    data = json.loads(stdin_fh.read())
username = str(data.get("username", "")).strip()
password = data.get("password")

if not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", username):
    raise SystemExit(f"Invalid username: {username!r}")
if not isinstance(password, str) or len(password) < 8:
    raise SystemExit("Temporary desktop password must be at least 8 characters")

user_file.write_text(username, encoding="utf-8")
fd = os.open(pass_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(password)
PYEOF

USERNAME="$(cat "$USER_FILE")"
PASSWORD="$(cat "$PASS_FILE")"
HOME_DIR="$(getent passwd "$USERNAME" | cut -d: -f6)"
if [[ -z "$HOME_DIR" ]]; then
    HOME_DIR="/home/${USERNAME}"
fi
TARGET_UID="$(id -u "$USERNAME")"
TARGET_GID="$(id -g "$USERNAME")"

# 1. Headless DRM / virtual EDID configuration
mkdir -p /etc/modprobe.d /etc/X11/xorg.conf.d
cat > /etc/modprobe.d/mlgate-drm.conf <<'EOF'
options nvidia-drm modeset=1
EOF

cat > /etc/X11/xorg.conf.d/10-headless.conf <<'EOF'
Section "Monitor"
    Identifier "MLGateVirtualMonitor"
    HorizSync 28.0-80.0
    VertRefresh 48.0-75.0
    Modeline "1920x1080_60.00" 173.00 1920 2048 2248 2576 1080 1083 1088 1120 -hsync +vsync
EndSection
EOF

# 2. Enable GDM Wayland autologin
mkdir -p /etc/gdm3
cat > /etc/gdm3/custom.conf <<EOF
[daemon]
WaylandEnable=true
AutomaticLoginEnable=true
AutomaticLogin=${USERNAME}
EOF

# 3. Configure GNOME Remote Desktop (RDP)
TLS_DIR="/var/lib/gnome-remote-desktop"
mkdir -p "$TLS_DIR"
if [[ ! -f "${TLS_DIR}/rdp-tls.crt" || ! -f "${TLS_DIR}/rdp-tls.key" ]]; then
    openssl req -new -newkey rsa:2048 -days 3650 -nodes -x509 \
        -subj "/CN=mlgate-desktop" \
        -keyout "${TLS_DIR}/rdp-tls.key" \
        -out "${TLS_DIR}/rdp-tls.crt" >/dev/null 2>&1
    chmod 0600 "${TLS_DIR}/rdp-tls.key"
    chmod 0644 "${TLS_DIR}/rdp-tls.crt"
fi

if command -v grdctl >/dev/null 2>&1; then
    if grdctl --system rdp set-tls-cert "${TLS_DIR}/rdp-tls.crt" >/dev/null 2>&1; then
        grdctl --system rdp set-tls-key "${TLS_DIR}/rdp-tls.key" >/dev/null 2>&1 || true
        grdctl --system rdp set-credentials "$USERNAME" "$PASSWORD" >/dev/null 2>&1 || true
        grdctl --system rdp enable >/dev/null 2>&1 || true
        systemctl enable --now gnome-remote-desktop.service >/dev/null 2>&1 || true
    else
        USER_TLS_DIR="${HOME_DIR}/.local/share/gnome-remote-desktop"
        install -d -m 0700 -o "$TARGET_UID" -g "$TARGET_GID" "$USER_TLS_DIR"
        cp -f "${TLS_DIR}/rdp-tls.crt" "${USER_TLS_DIR}/rdp-tls.crt"
        cp -f "${TLS_DIR}/rdp-tls.key" "${USER_TLS_DIR}/rdp-tls.key"
        chown "${TARGET_UID}:${TARGET_GID}" "${USER_TLS_DIR}/rdp-tls.crt" "${USER_TLS_DIR}/rdp-tls.key"
        chmod 0600 "${USER_TLS_DIR}/rdp-tls.key"
        runuser -u "$USERNAME" -- env XDG_RUNTIME_DIR="/run/user/${TARGET_UID}" \
            grdctl rdp set-tls-cert "${USER_TLS_DIR}/rdp-tls.crt" >/dev/null 2>&1 || true
        runuser -u "$USERNAME" -- env XDG_RUNTIME_DIR="/run/user/${TARGET_UID}" \
            grdctl rdp set-tls-key "${USER_TLS_DIR}/rdp-tls.key" >/dev/null 2>&1 || true
        runuser -u "$USERNAME" -- env XDG_RUNTIME_DIR="/run/user/${TARGET_UID}" \
            grdctl rdp set-credentials "$USERNAME" "$PASSWORD" >/dev/null 2>&1 || true
        runuser -u "$USERNAME" -- env XDG_RUNTIME_DIR="/run/user/${TARGET_UID}" \
            grdctl rdp enable >/dev/null 2>&1 || true
    fi
fi

# 4. Configure Sunshine temporary web UI / pairing password
SUNSHINE_CONF_DIR="${HOME_DIR}/.config/sunshine"
install -d -m 0700 -o "$TARGET_UID" -g "$TARGET_GID" "$SUNSHINE_CONF_DIR"
if command -v sunshine >/dev/null 2>&1; then
    runuser -u "$USERNAME" -- env HOME="$HOME_DIR" \
        sunshine --creds "$USERNAME" "$PASSWORD" >/dev/null 2>&1 || true
fi

# 5. Ensure user session linger and restart GDM/display session
loginctl enable-linger "$USERNAME" >/dev/null 2>&1 || true
systemctl restart gdm3 >/dev/null 2>&1 || true
if command -v sunshine >/dev/null 2>&1; then
    runuser -u "$USERNAME" -- env XDG_RUNTIME_DIR="/run/user/${TARGET_UID}" \
        systemctl --user enable --now sunshine.service >/dev/null 2>&1 || true
fi

VM_IP=""
DEFAULT_IF="$(ip -4 route show default 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="dev") {print $(i+1); exit}}' || true)"
if [[ -n "$DEFAULT_IF" && ! "$DEFAULT_IF" =~ ^(lo|docker0|br-.*|veth.*|virbr.*)$ ]]; then
    VM_IP="$(ip -4 -o addr show dev "$DEFAULT_IF" scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)"
fi
if [[ -z "$VM_IP" ]]; then
    VM_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(lo|docker0|br-|veth|virbr)/ {print $4; exit}' | cut -d/ -f1 || true)"
fi
printf '{"ip": "%s"}\n' "$VM_IP"
