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
DISPLAY_IDX_FILE="${TMP_DIR}/display_gpu_index"

exec 3<&0
python3 - "$USER_FILE" "$PASS_FILE" "${DISPLAY_IDX_FILE:-}" <<'PYEOF'
import json
import os
import re
import sys
from pathlib import Path

user_file = Path(sys.argv[1])
pass_file = Path(sys.argv[2])
display_idx_arg = sys.argv[3] if len(sys.argv) > 3 else ""

with os.fdopen(3, "r", encoding="utf-8") as stdin_fh:
    data = json.loads(stdin_fh.read())
username = str(data.get("username", "")).strip()
password = data.get("password")
raw_display_idx = data.get("display_gpu_index")

if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", username):
    raise SystemExit(f"Invalid username: {username!r}")
if password is not None:
    if not isinstance(password, str) or len(password) < 8:
        raise SystemExit("Desktop password must be at least 8 characters")
display_idx_str = ""
if raw_display_idx is not None:
    if (
        not isinstance(raw_display_idx, int)
        or isinstance(raw_display_idx, bool)
        or raw_display_idx < 0
    ):
        raise SystemExit(f"Invalid display_gpu_index: {raw_display_idx!r}")
    display_idx_str = str(raw_display_idx)

user_file.write_text(username, encoding="utf-8")
if display_idx_arg:
    Path(display_idx_arg).write_text(display_idx_str, encoding="utf-8")
fd = os.open(pass_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    if password is not None:
        fh.write(password)
PYEOF

USERNAME="$(cat "$USER_FILE")"
PASSWORD="$(cat "$PASS_FILE")"
DISPLAY_GPU_INDEX="$(cat "$DISPLAY_IDX_FILE")"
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
USER_PASS_FILE="${TMP_DIR}/user-password"
chmod 0711 "$TMP_DIR"
install -m 0400 -o "$TARGET_UID" -g "$TARGET_GID" "$PASS_FILE" "$USER_PASS_FILE"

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

# 1. Headless DRM virtual display, display GPU pinning, kernel input devices, and capabilities
NEED_GDM_RESTART=0
TARGET_DISPLAY_VENDOR=""
TARGET_DISPLAY_RENDER_NODE=""

configure_display_gpu_policy() {
    local pci_sysfs="${MLGATE_PCI_SYSFS:-/sys/bus/pci/devices}"
    local display_cfg="${MLGATE_DISPLAY_GPU_CONFIG:-/etc/mlgate/display-gpu.json}"
    local mutter_rules="${MLGATE_MUTTER_UDEV_RULES:-/etc/udev/rules.d/61-mlgate-mutter-gpu.rules}"
    local drm_conf="${MLGATE_DRM_MODPROBE_CONF:-/etc/modprobe.d/mlgate-drm.conf}"
    local mesa_egl_json="${MLGATE_MESA_EGL_VENDOR_JSON:-/usr/share/glvnd/egl_vendor.d/50_mesa.json}"
    local user_env_file="${HOME_DIR}/.config/environment.d/60-mlgate-display-gpu.conf"

    local policy_out
    policy_out="$(python3 - "$DISPLAY_GPU_INDEX" "$pci_sysfs" "$display_cfg" "$mutter_rules" "$drm_conf" "$mesa_egl_json" "$user_env_file" <<'PYEOF'
import json
import os
import sys
from pathlib import Path

raw_idx = sys.argv[1].strip()
pci_root = Path(sys.argv[2])
display_cfg = Path(sys.argv[3])
mutter_rules = Path(sys.argv[4])
drm_conf = Path(sys.argv[5])
mesa_egl_json = Path(sys.argv[6])
user_env_file = Path(sys.argv[7])

GPU_VENDORS = {"0x10de", "0x1002", "0x8086"}


def write_if_changed(path: Path, content: str, mode: int = 0o644) -> bool:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True


def remove_if_exists(path: Path) -> bool:
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


changed = False
udev_changed = False
target_vendor = ""
target_render = ""
desired_modeset = "1"
mesa_egl_active = ""

if raw_idx:
    idx = int(raw_idx)
    gpus: list[tuple[str, str, Path]] = []
    if pci_root.is_dir():
        for dev_dir in sorted(pci_root.iterdir(), key=lambda p: p.name.lower()):
            if not dev_dir.is_dir():
                continue
            try:
                pci_class = (dev_dir / "class").read_text(encoding="utf-8").strip().lower()
                vendor = (dev_dir / "vendor").read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if pci_class.startswith("0x03") and vendor in GPU_VENDORS:
                gpus.append((dev_dir.name.lower(), vendor, dev_dir))

    if idx < 0 or idx >= len(gpus):
        raise SystemExit(
            f"display_gpu_index {idx} is out of range for detected PCI GPUs ({len(gpus)})"
        )

    target_pci, target_vendor, target_dir = gpus[idx]
    other_pcis = [addr for i, (addr, _, _) in enumerate(gpus) if i != idx]

    drm_subdir = target_dir / "drm"
    render_prefix = "render" + "D"
    if drm_subdir.is_dir():
        renders = sorted(
            p.name for p in drm_subdir.iterdir() if p.name.startswith(render_prefix)
        )
        if renders:
            target_render = f"/dev/dri/{renders[0]}"

    cfg_text = json.dumps({"pci_address": target_pci}, sort_keys=True) + "\n"
    if write_if_changed(display_cfg, cfg_text, 0o644):
        changed = True

    rule_lines = [
        "# Managed by ml-gate desktop-init",
        f'SUBSYSTEM=="drm", ENV{{DEVTYPE}}=="drm_minor", SUBSYSTEMS=="pci", KERNELS=="{target_pci}", TAG+="mutter-device-preferred-primary"',
    ]
    for other_pci in other_pcis:
        rule_lines.append(
            f'SUBSYSTEM=="drm", ENV{{DEVTYPE}}=="drm_minor", SUBSYSTEMS=="pci", KERNELS=="{other_pci}", TAG+="mutter-device-ignore"'
        )
    if write_if_changed(mutter_rules, "\n".join(rule_lines) + "\n", 0o644):
        changed = True
        udev_changed = True

    if target_vendor != "0x10de":
        desired_modeset = "0"
        env_lines = [
            "# Managed by ml-gate desktop-init: keep desktop rendering on non-NVIDIA display GPU",
            "__GLX_VENDOR_LIBRARY_NAME=mesa",
        ]
        if mesa_egl_json.is_file():
            mesa_egl_active = str(mesa_egl_json)
            env_lines.append(f"__EGL_VENDOR_LIBRARY_FILENAMES={mesa_egl_active}")
        if write_if_changed(user_env_file, "\n".join(env_lines) + "\n", 0o644):
            changed = True
    else:
        if remove_if_exists(user_env_file):
            changed = True
else:
    if remove_if_exists(display_cfg):
        changed = True
    if remove_if_exists(mutter_rules):
        changed = True
        udev_changed = True
    if remove_if_exists(user_env_file):
        changed = True

drm_text = f"options nvidia-drm modeset={desired_modeset}\n"
if write_if_changed(drm_conf, drm_text, 0o644):
    changed = True

for val in (
    "1" if changed else "0",
    "1" if udev_changed else "0",
    target_vendor,
    target_render,
    desired_modeset,
    mesa_egl_active,
    "END",
):
    print(val)
PYEOF
)"

    local policy_changed udev_changed desired_modeset _policy_end
    {
        read -r policy_changed
        read -r udev_changed
        read -r TARGET_DISPLAY_VENDOR
        read -r TARGET_DISPLAY_RENDER_NODE
        read -r desired_modeset
        read -r TARGET_MESA_EGL_JSON
        read -r _policy_end
    } <<< "$policy_out"

    if [[ -d "${HOME_DIR}/.config/environment.d" ]]; then
        chown "${TARGET_UID}:${TARGET_GID}" "${HOME_DIR}/.config/environment.d" || true
    fi
    if [[ -f "$user_env_file" ]]; then
        chown "${TARGET_UID}:${TARGET_GID}" "$user_env_file" || true
    fi

    if [[ "$policy_changed" == "1" ]]; then
        NEED_GDM_RESTART=1
    fi

    if [[ "${MLGATE_SKIP_RUNTIME_RELOAD:-0}" != "1" ]]; then
        if [[ "$udev_changed" == "1" ]] && command -v udevadm >/dev/null 2>&1; then
            udevadm control --reload-rules >/dev/null 2>&1 || true
            udevadm trigger --subsystem-match=drm >/dev/null 2>&1 || true
            udevadm settle >/dev/null 2>&1 || true
        fi
        if [[ -r /sys/module/nvidia_drm/parameters/modeset ]]; then
            local cur_ms
            cur_ms="$(cat /sys/module/nvidia_drm/parameters/modeset 2>/dev/null || true)"
            if [[ "$desired_modeset" == "0" && "$cur_ms" == "Y" ]] || [[ "$desired_modeset" == "1" && "$cur_ms" == "N" ]]; then
                systemctl stop gdm3 >/dev/null 2>&1 || true
                if ! modprobe -r nvidia_drm >&2; then
                    echo "Warning: failed to unload nvidia_drm for modeset=${desired_modeset} reload (mutter udev rules still isolate GPU)" >&2
                elif ! modprobe nvidia_drm "modeset=${desired_modeset}" >&2; then
                    echo "Warning: failed to reload nvidia_drm with modeset=${desired_modeset}" >&2
                fi
                NEED_GDM_RESTART=1
            fi
        fi
    fi
}

TARGET_MESA_EGL_JSON=""
configure_display_gpu_policy

modprobe uinput >/dev/null 2>&1 || true
modprobe uhid >/dev/null 2>&1 || true

USER_GROUPS=" $(id -Gn "$USERNAME" 2>/dev/null || true) "
MISSING_GROUPS=()
for grp in input video render; do
    if getent group "$grp" >/dev/null 2>&1 && [[ "$USER_GROUPS" != *" $grp "* ]]; then
        MISSING_GROUPS+=("$grp")
    fi
done
if [[ "${#MISSING_GROUPS[@]}" -gt 0 ]]; then
    OLD_IFS="$IFS"
    IFS=,
    usermod -aG "${MISSING_GROUPS[*]}" "$USERNAME" >&2 || true
    IFS="$OLD_IFS"
fi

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

AMDGPU_UNBIND_UNIT="/etc/systemd/system/mlgate-amdgpu-unbind.service"
DESIRED_AMDGPU_UNBIND="$(cat <<'EOF'
[Unit]
Description=Unbind amdgpu PCI devices cleanly before VM shutdown
Before=display-manager.service gdm.service gdm3.service systemd-user-sessions.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=/bin/sh -c 'for d in /sys/bus/pci/drivers/amdgpu/0000:*; do [ -e "$d" ] && printf "%s" "$(basename "$d")" > /sys/bus/pci/drivers/amdgpu/unbind || true; done'

[Install]
WantedBy=multi-user.target
EOF
)"
CURRENT_AMDGPU_UNBIND=""
if [[ -f "$AMDGPU_UNBIND_UNIT" ]]; then
    CURRENT_AMDGPU_UNBIND="$(cat "$AMDGPU_UNBIND_UNIT")"
fi
if [[ "$CURRENT_AMDGPU_UNBIND" != "$DESIRED_AMDGPU_UNBIND" ]]; then
    printf '%s\n' "$DESIRED_AMDGPU_UNBIND" > "$AMDGPU_UNBIND_UNIT"
    chmod 0644 "$AMDGPU_UNBIND_UNIT"
    systemctl daemon-reload >&2
fi
systemctl enable --now mlgate-amdgpu-unbind.service >/dev/null 2>&1 || true

VDISP_RESULT="$(/usr/local/sbin/mlgate-virtual-display)"
echo "virtual-display: ${VDISP_RESULT}" >&2
if [[ "$VDISP_RESULT" == forced:* ]]; then
    NEED_GDM_RESTART=1
fi

# 2. Configure Debian GDM Wayland autologin (/etc/gdm3/daemon.conf) and disable
#    screen lock / idle blanking (passwordless SSH-only users cannot unlock GDM)
mkdir -p /etc/gdm3
GDM_CONF="/etc/gdm3/daemon.conf"
GDM_READY_MARKER="/etc/gdm3/mlgate-configured"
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
if [[ ! -f "$GDM_READY_MARKER" ]]; then
    printf 'configured\n' > "$GDM_READY_MARKER"
    chmod 0644 "$GDM_READY_MARKER"
    NEED_GDM_RESTART=1
fi
rm -f /etc/gdm3/custom.conf

ensure_desktop_dconf() {
    local dconf_root="${MLGATE_DCONF_ROOT:-/etc/dconf}"
    local profile_file="${dconf_root}/profile/user"
    local local_db_file="${dconf_root}/db/local.d/00-mlgate-desktop"
    local changed=0

    mkdir -p "${dconf_root}/profile" "${dconf_root}/db/local.d"
    local desired_profile
    desired_profile="$(cat <<'EOF'
user-db:user
system-db:local
EOF
)"
    if [[ ! -f "$profile_file" ]] || [[ "$(cat "$profile_file" 2>/dev/null || true)" != "$desired_profile" ]]; then
        printf '%s\n' "$desired_profile" > "$profile_file"
        chmod 0644 "$profile_file"
        changed=1
    fi

    local desired_db
    desired_db="$(cat <<'EOF'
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
)"
    if [[ ! -f "$local_db_file" ]] || [[ "$(cat "$local_db_file" 2>/dev/null || true)" != "$desired_db" ]]; then
        printf '%s\n' "$desired_db" > "$local_db_file"
        chmod 0644 "$local_db_file"
        changed=1
    fi

    if [[ "$changed" == "1" ]] && command -v dconf >/dev/null 2>&1; then
        dconf update >&2 || true
    fi
}

ensure_desktop_dconf

# 3. Ensure user XDG directories exist with correct user ownership (never root)
for rel_dir in ".config" ".config/sunshine" ".local" ".local/share" ".local/share/gnome-remote-desktop" ".local/share/keyrings"; do
    mkdir -p "${HOME_DIR}/${rel_dir}"
    chown "${TARGET_UID}:${TARGET_GID}" "${HOME_DIR}/${rel_dir}"
done
chmod 0700 "${HOME_DIR}/.config/sunshine" "${HOME_DIR}/.local/share/gnome-remote-desktop" "${HOME_DIR}/.local/share/keyrings"

# 4. Ensure user linger, user systemd bus, and active GNOME Wayland session
if [[ ! -f "/var/lib/systemd/linger/${USERNAME}" ]]; then
    loginctl enable-linger "$USERNAME" >&2
fi
if ! systemctl is-active --quiet "user@${TARGET_UID}.service"; then
    systemctl start "user@${TARGET_UID}.service" >&2
fi

for _ in $(seq 1 75); do
    if [[ -S "${RUNTIME_DIR}/bus" ]]; then
        break
    fi
    sleep 0.2
done
if [[ ! -S "${RUNTIME_DIR}/bus" ]]; then
    echo "Timed out waiting for user D-Bus socket at ${RUNTIME_DIR}/bus" >&2
    exit 1
fi

# Synchronize display-GPU GLX/EGL environment into already-running user systemd manager
# and check GNOME Shell state in a single user session invocation.
if ! run_as_user bash -s "$TARGET_DISPLAY_VENDOR" "$TARGET_MESA_EGL_JSON" <<'USEREOF'
set -euo pipefail
display_vendor="$1"
mesa_egl_json="$2"
if [[ -n "$display_vendor" && "$display_vendor" != "0x10de" ]]; then
    if [[ -n "$mesa_egl_json" ]]; then
        systemctl --user set-environment \
            "__GLX_VENDOR_LIBRARY_NAME=mesa" \
            "__EGL_VENDOR_LIBRARY_FILENAMES=${mesa_egl_json}" >&2 || true
    else
        systemctl --user set-environment \
            "__GLX_VENDOR_LIBRARY_NAME=mesa" >&2 || true
        systemctl --user unset-environment \
            "__EGL_VENDOR_LIBRARY_FILENAMES" >&2 || true
    fi
else
    systemctl --user unset-environment \
        "__GLX_VENDOR_LIBRARY_NAME" "__EGL_VENDOR_LIBRARY_FILENAMES" >&2 || true
fi
systemctl --user is-active --quiet org.gnome.Shell@wayland.service
USEREOF
then
    NEED_GDM_RESTART=1
fi

if [[ ! -S "${RUNTIME_DIR}/wayland-0" ]]; then
    NEED_GDM_RESTART=1
fi

if [[ "$NEED_GDM_RESTART" == "1" ]]; then
    systemctl restart gdm3 >&2
    for _ in $(seq 1 125); do
        if [[ -S "${RUNTIME_DIR}/wayland-0" ]] && run_as_user systemctl --user is-active --quiet org.gnome.Shell@wayland.service; then
            break
        fi
        sleep 0.2
    done
    if [[ ! -S "${RUNTIME_DIR}/wayland-0" ]]; then
        echo "Timed out waiting for GNOME Wayland session (${RUNTIME_DIR}/wayland-0)" >&2
        exit 1
    fi
    # Give Mutter a moment to finish initial modesetting on the virtual output.
    sleep 2
fi

# 5. Configure GNOME Remote Desktop (user Desktop Sharing mirroring primary DP-1 on :3389)
#    Disable both the system Remote Login daemon and user --headless daemon so RDP
#    mirrors the primary Wayland desktop (with top bar / Activities / dock) shared
#    with Sunshine instead of spawning a bare secondary virtual monitor.
if systemctl is-enabled --quiet gnome-remote-desktop.service 2>/dev/null || systemctl is-active --quiet gnome-remote-desktop.service 2>/dev/null; then
    systemctl disable --now gnome-remote-desktop.service >/dev/null 2>&1 || true
fi

if ! command -v gnome-keyring-daemon >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq >&2
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends gnome-keyring >&2
fi

# Provision a passwordless unlocked default keyring for autologin user sessions
# when no keyring exists yet, so libsecret-backed grdctl credentials work unattended.
KEYRING_DIR="${HOME_DIR}/.local/share/keyrings"
KEYRING_CREATED=0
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
    KEYRING_CREATED=1
fi

USER_TLS_DIR="${HOME_DIR}/.local/share/gnome-remote-desktop"
TLS_CERT="${USER_TLS_DIR}/rdp-tls.crt"
TLS_KEY="${USER_TLS_DIR}/rdp-tls.key"
TLS_CREATED=0
if [[ ! -f "$TLS_CERT" || ! -f "$TLS_KEY" ]]; then
    openssl req -new -newkey rsa:2048 -days 3650 -nodes -x509 \
        -subj "/CN=mlgate-desktop" \
        -keyout "$TLS_KEY" \
        -out "$TLS_CERT" >/dev/null 2>&1
    chown "${TARGET_UID}:${TARGET_GID}" "$TLS_CERT" "$TLS_KEY"
    chmod 0600 "$TLS_KEY"
    chmod 0644 "$TLS_CERT"
    TLS_CREATED=1
fi

port_listening() {
    local port="$1"
    ss -H -ltn "sport = :${port}" 2>/dev/null | grep -q .
}

configure_rdp_service() {
    local rdp_need_restart=0
    if [[ "$NEED_GDM_RESTART" == "1" || "$KEYRING_CREATED" == "1" || "$TLS_CREATED" == "1" || -n "$PASSWORD" ]] \
        || ! port_listening 3389; then
        rdp_need_restart=1
    fi

    run_as_user env \
        MLGATE_PASS_FILE="$USER_PASS_FILE" \
        bash -s "$USERNAME" "$TLS_CERT" "$TLS_KEY" "$GRD_USER_UNIT" "$GRD_HEADLESS_UNIT" "$KEYRING_CREATED" "$rdp_need_restart" <<'USEREOF'
set -euo pipefail
username="$1"
tls_cert="$2"
tls_key="$3"
grd_user_unit="$4"
grd_headless_unit="$5"
keyring_created="$6"
rdp_need_restart="$7"
password="$(cat "$MLGATE_PASS_FILE")"

if command -v gsettings >/dev/null 2>&1; then
    gsettings set org.gnome.desktop.session idle-delay 0 >&2 || true
    gsettings set org.gnome.desktop.screensaver lock-enabled false >&2 || true
    gsettings set org.gnome.desktop.screensaver idle-activation-enabled false >&2 || true
    gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing' >&2 || true
    gsettings set org.gnome.desktop.remote-desktop.rdp screen-share-mode 'mirror-primary' >&2
fi

if systemctl --user is-enabled --quiet "$grd_headless_unit" 2>/dev/null || systemctl --user is-active --quiet "$grd_headless_unit" 2>/dev/null; then
    systemctl --user disable --now "$grd_headless_unit" >/dev/null 2>&1 || true
fi

systemctl --user enable gnome-keyring-daemon.socket gnome-keyring-daemon.service >/dev/null 2>&1 || true
if [[ "$keyring_created" == "1" ]] || ! systemctl --user is-active --quiet gnome-keyring-daemon.service; then
    systemctl --user restart gnome-keyring-daemon.service >&2 || true
fi

if [[ "$rdp_need_restart" == "1" ]] || ! systemctl --user is-active --quiet "$grd_user_unit"; then
    grdctl rdp set-tls-cert "$tls_cert" >&2
    grdctl rdp set-tls-key "$tls_key" >&2
    if [[ -n "$password" ]]; then
        grdctl rdp set-credentials "$username" "$password" >&2
    fi
    grdctl rdp disable-view-only >&2
    grdctl rdp enable >&2
    systemctl --user enable "$grd_user_unit" >&2
    systemctl --user restart "$grd_user_unit" >&2
fi
USEREOF
}

configure_rdp_service

# 6. Configure Sunshine (KMS capture + LAN Web UI + CSRF origin + optional creds)
VM_IP=""
DEFAULT_IF="$(ip -4 route show default 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="dev") {print $(i+1); exit}}' || true)"
if [[ -n "$DEFAULT_IF" && ! "$DEFAULT_IF" =~ ^(lo|docker0|br-.*|veth.*|virbr.*)$ ]]; then
    VM_IP="$(ip -4 -o addr show dev "$DEFAULT_IF" scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)"
fi
if [[ -z "$VM_IP" ]]; then
    VM_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(lo|docker0|br-|veth|virbr)/ {print $4; exit}' | cut -d/ -f1 || true)"
fi

SUNSHINE_CONF_BEFORE=""
if [[ -f "${HOME_DIR}/.config/sunshine/sunshine.conf" ]]; then
    SUNSHINE_CONF_BEFORE="$(sha256sum "${HOME_DIR}/.config/sunshine/sunshine.conf" 2>/dev/null | awk '{print $1}' || true)"
fi
SUNSHINE_CONF="${HOME_DIR}/.config/sunshine/sunshine.conf"
python3 - "$SUNSHINE_CONF" "$VM_IP" "$TARGET_DISPLAY_VENDOR" "$TARGET_DISPLAY_RENDER_NODE" <<'PYEOF'
import os
import sys
import tempfile
from pathlib import Path

conf_path = Path(sys.argv[1])
vm_ip = sys.argv[2].strip()
display_vendor = sys.argv[3].strip().lower() if len(sys.argv) > 3 else ""
display_render = sys.argv[4].strip() if len(sys.argv) > 4 else ""
target_origin = f"https://{vm_ip}:47990" if vm_ip else ""

use_vaapi = bool(display_vendor and display_vendor != "0x10de")
managed_overrides: dict[str, str] = {}
if use_vaapi:
    managed_overrides["encoder"] = "vaapi"
    managed_overrides["vaapi_rc"] = "vbr"
    managed_overrides["vaapi_strict_rc_buffer"] = "enabled"
    if display_render:
        managed_overrides["adapter_name"] = display_render

lines = conf_path.read_text(encoding="utf-8").splitlines() if conf_path.exists() else []
out_lines: list[str] = []
existing_keys: set[str] = set()
changed = False

for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        key, val = stripped.split("=", 1)
        key_name = key.strip()
        val_clean = val.strip()
        if not use_vaapi:
            if key_name == "encoder" and val_clean == "vaapi":
                changed = True
                continue
            if key_name == "adapter_name" and val_clean.startswith("/dev/dri/"):
                changed = True
                continue
            if key_name == "vaapi_rc" and val_clean == "vbr":
                changed = True
                continue
            if key_name == "vaapi_strict_rc_buffer" and val_clean == "enabled":
                changed = True
                continue
        existing_keys.add(key_name)
        if key_name == "csrf_allowed_origins" and target_origin:
            origins = [o.strip() for o in val.split(",") if o.strip()]
            if target_origin not in origins:
                origins.append(target_origin)
                changed = True
            out_lines.append(f"csrf_allowed_origins = {', '.join(origins)}")
            continue
        if key_name in managed_overrides:
            desired_val = managed_overrides[key_name]
            if val_clean != desired_val:
                changed = True
            out_lines.append(f"{key_name} = {desired_val}")
            continue
    out_lines.append(line)

defaults: list[tuple[str, str]] = [
    ("capture", "kms"),
    ("origin_web_ui_allowed", "lan"),
    ("system_tray", "disabled"),
    ("packetsize", "1200"),
]
if target_origin:
    defaults.append(("csrf_allowed_origins", target_origin))
for key, val in managed_overrides.items():
    defaults.append((key, val))

for key, val in defaults:
    if key not in existing_keys:
        out_lines.append(f"{key} = {val}")
        changed = True

if changed or not conf_path.exists():
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sunshine.conf.", dir=str(conf_path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out_lines) + "\n")
        os.replace(tmp_path, conf_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
PYEOF
chown "${TARGET_UID}:${TARGET_GID}" "$SUNSHINE_CONF"
chmod 0600 "$SUNSHINE_CONF"
SUNSHINE_CONF_AFTER="$(sha256sum "$SUNSHINE_CONF" 2>/dev/null | awk '{print $1}' || true)"

configure_sunshine_service() {
    local sunshine_need_restart=0
    if [[ "$NEED_GDM_RESTART" == "1" || "$SUNSHINE_CONF_BEFORE" != "$SUNSHINE_CONF_AFTER" || -n "$PASSWORD" ]] \
        || ! port_listening 47990; then
        sunshine_need_restart=1
    fi

    run_as_user env \
        MLGATE_PASS_FILE="$USER_PASS_FILE" \
        bash -s "$USERNAME" "$SUNSHINE_UNIT" "$sunshine_need_restart" <<'USEREOF'
set -euo pipefail
username="$1"
sunshine_unit="$2"
sunshine_need_restart="$3"
password="$(cat "$MLGATE_PASS_FILE")"

if [[ -n "$password" ]]; then
    sunshine --creds "$username" "$password" >&2
fi
systemctl --user enable "$sunshine_unit" >&2
if [[ "$sunshine_need_restart" == "1" ]] || ! systemctl --user is-active --quiet "$sunshine_unit"; then
    systemctl --user restart "$sunshine_unit" >&2
fi
USEREOF
}

configure_sunshine_service

# 7. Verify both RDP (:3389) and Sunshine Web UI (:47990) are listening
READY=0
for _ in $(seq 1 125); do
    if port_listening 3389 \
        && port_listening 47990 \
        && run_as_user systemctl --user is-active --quiet "$GRD_USER_UNIT" "$SUNSHINE_UNIT"; then
        READY=1
        break
    fi
    sleep 0.2
done

if [[ "$READY" != "1" ]]; then
    echo "Desktop services failed to become ready (3389/47990)" >&2
    run_as_user systemctl --user status "$GRD_USER_UNIT" "$SUNSHINE_UNIT" --no-pager >&2 || true
    ss -tulpn >&2 || true
    exit 1
fi

printf '{"ip": "%s"}\n' "$VM_IP"
