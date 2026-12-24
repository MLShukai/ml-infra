#!/usr/bin/env bash
set -euo pipefail

# Configure headless GNOME Wayland, virtual DRM display, GDM autologin,
# GNOME Remote Desktop (headless RDP), and Sunshine KMS+NVENC/VAAPI inside
# a desktop VM via QEMU Guest Agent:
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
RUNTIME_DIR="/run/user/${TARGET_UID}"
DBUS_ADDR="unix:path=${RUNTIME_DIR}/bus"
SUNSHINE_UNIT="app-dev.lizardbyte.app.Sunshine.service"
GRD_USER_UNIT="gnome-remote-desktop.service"
GRD_HEADLESS_UNIT="gnome-remote-desktop-headless.service"

run_as_user() {
    runuser -u "$USERNAME" -- env \
        HOME="$HOME_DIR" \
        XDG_RUNTIME_DIR="$RUNTIME_DIR" \
        DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDR" \
        "$@"
}

if ! command -v sunshine >/dev/null 2>&1; then
    echo "sunshine binary is not installed in this desktop VM" >&2
    exit 1
fi
if ! command -v grdctl >/dev/null 2>&1; then
    echo "grdctl binary is not installed in this desktop VM" >&2
    exit 1
fi

# 1. Headless DRM virtual display, kernel input devices, and capabilities
mkdir -p /etc/modprobe.d
cat > /etc/modprobe.d/mlgate-drm.conf <<'EOF'
options nvidia-drm modeset=1
EOF

modprobe uinput >/dev/null 2>&1 || true
modprobe uhid >/dev/null 2>&1 || true

for grp in input video render; do
    if getent group "$grp" >/dev/null 2>&1; then
        usermod -aG "$grp" "$USERNAME" >&2 || true
    fi
done

SUNSHINE_BIN="$(readlink -f "$(command -v sunshine)")"
if command -v setcap >/dev/null 2>&1; then
    if ! getcap "$SUNSHINE_BIN" 2>/dev/null | grep -q "cap_sys_admin"; then
        setcap cap_sys_admin,cap_sys_nice+p "$SUNSHINE_BIN" >&2
    fi
fi

if [[ ! -f /usr/local/sbin/mlgate-virtual-display ]]; then
    echo "/usr/local/sbin/mlgate-virtual-display is missing" >&2
    exit 1
fi
chmod 0755 /usr/local/sbin/mlgate-virtual-display

VDISP_UNIT="/etc/systemd/system/mlgate-virtual-display.service"
if [[ ! -f "$VDISP_UNIT" ]]; then
    cat > "$VDISP_UNIT" <<'EOF'
[Unit]
Description=Configure ml-gate headless DRM virtual display
After=sys-kernel-debug.mount systemd-udev-settle.service
Before=display-manager.service gdm.service gdm3.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mlgate-virtual-display
RemainAfterExit=yes

[Install]
WantedBy=graphical.target
EOF
    chmod 0644 "$VDISP_UNIT"
    systemctl daemon-reload >&2
fi
systemctl enable mlgate-virtual-display.service >/dev/null 2>&1 || true

VDISP_RESULT="$(/usr/local/sbin/mlgate-virtual-display)"
echo "virtual-display: ${VDISP_RESULT}" >&2
NEED_GDM_RESTART=0
if [[ "$VDISP_RESULT" == forced:* ]]; then
    NEED_GDM_RESTART=1
fi

# 2. Configure Debian GDM Wayland autologin (/etc/gdm3/daemon.conf) and disable
#    screen lock / idle blanking (passwordless SSH-only users cannot unlock GDM)
mkdir -p /etc/gdm3
GDM_CONF="/etc/gdm3/daemon.conf"
DESIRED_GDM_CONF="$(cat <<EOF
[daemon]
WaylandEnable=true
AutomaticLoginEnable=true
AutomaticLogin=${USERNAME}
EOF
)"
CURRENT_GDM_CONF=""
if [[ -f "$GDM_CONF" ]]; then
    CURRENT_GDM_CONF="$(cat "$GDM_CONF")"
fi
if [[ "$CURRENT_GDM_CONF" != "$DESIRED_GDM_CONF" ]]; then
    printf '%s\n' "$DESIRED_GDM_CONF" > "$GDM_CONF"
    chmod 0644 "$GDM_CONF"
    NEED_GDM_RESTART=1
fi
rm -f /etc/gdm3/custom.conf

mkdir -p /etc/dconf/profile /etc/dconf/db/local.d
if [[ ! -f /etc/dconf/profile/user ]]; then
    cat > /etc/dconf/profile/user <<'EOF'
user-db:user
system-db:local
EOF
fi
cat > /etc/dconf/db/local.d/00-mlgate-desktop <<'EOF'
[org/gnome/desktop/session]
idle-delay=uint32 0

[org/gnome/desktop/screensaver]
lock-enabled=false
idle-activation-enabled=false

[org/gnome/settings-daemon/plugins/power]
sleep-inactive-ac-type='nothing'
sleep-inactive-battery-type='nothing'

[org/gnome/desktop/remote-desktop/rdp]
screen-share-mode='mirror-primary'
EOF
if command -v dconf >/dev/null 2>&1; then
    dconf update >&2 || true
fi

# 3. Ensure user XDG directories exist with correct user ownership (never root)
for rel_dir in ".config" ".config/sunshine" ".local" ".local/share" ".local/share/gnome-remote-desktop" ".local/share/keyrings"; do
    mkdir -p "${HOME_DIR}/${rel_dir}"
    chown "${TARGET_UID}:${TARGET_GID}" "${HOME_DIR}/${rel_dir}"
done
chmod 0700 "${HOME_DIR}/.config/sunshine" "${HOME_DIR}/.local/share/gnome-remote-desktop" "${HOME_DIR}/.local/share/keyrings"

# 4. Ensure user linger, user systemd bus, and active GNOME Wayland session
loginctl enable-linger "$USERNAME" >&2
systemctl start "user@${TARGET_UID}.service" >&2

for _ in $(seq 1 30); do
    if [[ -S "${RUNTIME_DIR}/bus" ]]; then
        break
    fi
    sleep 0.5
done
if [[ ! -S "${RUNTIME_DIR}/bus" ]]; then
    echo "Timed out waiting for user D-Bus socket at ${RUNTIME_DIR}/bus" >&2
    exit 1
fi

if [[ ! -S "${RUNTIME_DIR}/wayland-0" ]] || ! run_as_user systemctl --user is-active --quiet org.gnome.Shell@wayland.service; then
    NEED_GDM_RESTART=1
fi

if [[ "$NEED_GDM_RESTART" == "1" ]]; then
    systemctl restart gdm3 >&2
    for _ in $(seq 1 50); do
        if [[ -S "${RUNTIME_DIR}/wayland-0" ]] && run_as_user systemctl --user is-active --quiet org.gnome.Shell@wayland.service; then
            break
        fi
        sleep 0.5
    done
    if [[ ! -S "${RUNTIME_DIR}/wayland-0" ]]; then
        echo "Timed out waiting for GNOME Wayland session (${RUNTIME_DIR}/wayland-0)" >&2
        exit 1
    fi
    # Give Mutter a moment to finish initial modesetting on the virtual output.
    sleep 2
fi

if command -v gsettings >/dev/null 2>&1; then
    run_as_user gsettings set org.gnome.desktop.session idle-delay 0 >&2 || true
    run_as_user gsettings set org.gnome.desktop.screensaver lock-enabled false >&2 || true
    run_as_user gsettings set org.gnome.desktop.screensaver idle-activation-enabled false >&2 || true
    run_as_user gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing' >&2 || true
fi

# 5. Configure GNOME Remote Desktop (user Desktop Sharing mirroring primary DP-1 on :3389)
#    Disable both the system Remote Login daemon and user --headless daemon so RDP
#    mirrors the primary Wayland desktop (with top bar / Activities / dock) shared
#    with Sunshine instead of spawning a bare secondary virtual monitor.
systemctl disable --now gnome-remote-desktop.service >/dev/null 2>&1 || true
run_as_user systemctl --user disable --now "$GRD_HEADLESS_UNIT" >/dev/null 2>&1 || true

if ! command -v gnome-keyring-daemon >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq >&2
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends gnome-keyring >&2
fi

# Provision a passwordless unlocked default keyring for autologin user sessions
# when no keyring exists yet, so libsecret-backed grdctl credentials work unattended.
KEYRING_DIR="${HOME_DIR}/.local/share/keyrings"
if [[ ! -f "${KEYRING_DIR}/default" && ! -f "${KEYRING_DIR}/login.keyring" ]]; then
    cat > "${KEYRING_DIR}/login.keyring" <<'EOF'
[keyring]
display-name=Login
ctime=0
mtime=0
lock-on-idle=false
lock-after=false
EOF
    printf 'login' > "${KEYRING_DIR}/default"
    chown "${TARGET_UID}:${TARGET_GID}" "${KEYRING_DIR}/login.keyring" "${KEYRING_DIR}/default"
    chmod 0600 "${KEYRING_DIR}/login.keyring" "${KEYRING_DIR}/default"
fi

run_as_user systemctl --user enable gnome-keyring-daemon.socket gnome-keyring-daemon.service >/dev/null 2>&1 || true
run_as_user systemctl --user restart gnome-keyring-daemon.service >&2 || true

USER_TLS_DIR="${HOME_DIR}/.local/share/gnome-remote-desktop"
TLS_CERT="${USER_TLS_DIR}/rdp-tls.crt"
TLS_KEY="${USER_TLS_DIR}/rdp-tls.key"
if [[ ! -f "$TLS_CERT" || ! -f "$TLS_KEY" ]]; then
    openssl req -new -newkey rsa:2048 -days 3650 -nodes -x509 \
        -subj "/CN=mlgate-desktop" \
        -keyout "$TLS_KEY" \
        -out "$TLS_CERT" >/dev/null 2>&1
    chown "${TARGET_UID}:${TARGET_GID}" "$TLS_CERT" "$TLS_KEY"
    chmod 0600 "$TLS_KEY"
    chmod 0644 "$TLS_CERT"
fi

if command -v gsettings >/dev/null 2>&1; then
    run_as_user gsettings set org.gnome.desktop.remote-desktop.rdp screen-share-mode 'mirror-primary' >&2
fi
run_as_user grdctl rdp set-tls-cert "$TLS_CERT" >&2
run_as_user grdctl rdp set-tls-key "$TLS_KEY" >&2
run_as_user grdctl rdp set-credentials "$USERNAME" "$PASSWORD" >&2
run_as_user grdctl rdp disable-view-only >&2
run_as_user grdctl rdp enable >&2
run_as_user systemctl --user enable "$GRD_USER_UNIT" >&2
run_as_user systemctl --user restart "$GRD_USER_UNIT" >&2

# 6. Configure Sunshine (KMS capture + LAN Web UI + CSRF origin + temporary creds)
VM_IP=""
DEFAULT_IF="$(ip -4 route show default 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="dev") {print $(i+1); exit}}' || true)"
if [[ -n "$DEFAULT_IF" && ! "$DEFAULT_IF" =~ ^(lo|docker0|br-.*|veth.*|virbr.*)$ ]]; then
    VM_IP="$(ip -4 -o addr show dev "$DEFAULT_IF" scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)"
fi
if [[ -z "$VM_IP" ]]; then
    VM_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(lo|docker0|br-|veth|virbr)/ {print $4; exit}' | cut -d/ -f1 || true)"
fi

SUNSHINE_CONF="${HOME_DIR}/.config/sunshine/sunshine.conf"
python3 - "$SUNSHINE_CONF" "$VM_IP" <<'PYEOF'
import sys
from pathlib import Path

conf_path = Path(sys.argv[1])
vm_ip = sys.argv[2].strip()
target_origin = f"https://{vm_ip}:47990" if vm_ip else ""

lines = conf_path.read_text(encoding="utf-8").splitlines() if conf_path.exists() else []
out_lines: list[str] = []
existing_keys: set[str] = set()
changed = False

for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        key, val = stripped.split("=", 1)
        key_name = key.strip()
        existing_keys.add(key_name)
        if key_name == "csrf_allowed_origins" and target_origin:
            origins = [o.strip() for o in val.split(",") if o.strip()]
            if target_origin not in origins:
                origins.append(target_origin)
                changed = True
            out_lines.append(f"csrf_allowed_origins = {', '.join(origins)}")
            continue
    out_lines.append(line)

defaults: list[tuple[str, str]] = [
    ("capture", "kms"),
    ("origin_web_ui_allowed", "lan"),
    ("system_tray", "disabled"),
]
if target_origin:
    defaults.append(("csrf_allowed_origins", target_origin))

for key, val in defaults:
    if key not in existing_keys:
        out_lines.append(f"{key} = {val}")
        changed = True

if changed or not conf_path.exists():
    conf_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PYEOF
chown "${TARGET_UID}:${TARGET_GID}" "$SUNSHINE_CONF"
chmod 0600 "$SUNSHINE_CONF"

run_as_user sunshine --creds "$USERNAME" "$PASSWORD" >&2
run_as_user systemctl --user enable "$SUNSHINE_UNIT" >&2
run_as_user systemctl --user restart "$SUNSHINE_UNIT" >&2

# 7. Verify both RDP (:3389) and Sunshine Web UI (:47990) are listening
port_listening() {
    local port="$1"
    ss -H -ltn "sport = :${port}" 2>/dev/null | grep -q .
}

READY=0
for _ in $(seq 1 50); do
    if run_as_user systemctl --user is-active --quiet "$GRD_USER_UNIT" \
        && run_as_user systemctl --user is-active --quiet "$SUNSHINE_UNIT" \
        && port_listening 3389 \
        && port_listening 47990; then
        READY=1
        break
    fi
    sleep 0.5
done

if [[ "$READY" != "1" ]]; then
    echo "Desktop services failed to become ready (3389/47990)" >&2
    run_as_user systemctl --user status "$GRD_USER_UNIT" "$SUNSHINE_UNIT" --no-pager >&2 || true
    ss -tulpn >&2 || true
    exit 1
fi

printf '{"ip": "%s"}\n' "$VM_IP"
