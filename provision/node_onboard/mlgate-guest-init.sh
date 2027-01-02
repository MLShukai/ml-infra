#!/usr/bin/env bash
set -euo pipefail

# Idempotent guest initializer invoked via QEMU Guest Agent:
#   /usr/local/sbin/mlgate-guest-init --json-stdin

if [[ "${1:-}" != "--json-stdin" ]]; then
    echo "Usage: $0 --json-stdin" >&2
    exit 2
fi

TMP_ENV="$(mktemp /run/mlgate-guest-init.XXXXXX)"
chmod 0600 "$TMP_ENV"
cleanup() {
    rm -f "$TMP_ENV"
}
trap cleanup EXIT

exec 3<&0
python3 - "$TMP_ENV" <<'PYEOF'
import ipaddress
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

env_out = Path(sys.argv[1])
with os.fdopen(3, "r", encoding="utf-8") as stdin_fh:
    raw = stdin_fh.read()
data = json.loads(raw)

username = str(data.get("username", "")).strip()
if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", username):
    raise SystemExit(f"Invalid username: {username!r}")

uid = data.get("uid")
if not isinstance(uid, int) or isinstance(uid, bool) or not (20000 <= uid <= 59999):
    raise SystemExit(f"Invalid uid (must be 20000..59999): {uid!r}")

image = str(data.get("image", "default")).strip()
if image not in {"default", "desktop"}:
    raise SystemExit(f"Invalid image: {image!r}")

smb_ip = str(data.get("smb_ip", "")).strip()
if smb_ip:
    ipaddress.IPv4Address(smb_ip)

smb_secret = data.get("smb_secret")
if smb_secret is not None and not isinstance(smb_secret, str):
    raise SystemExit("smb_secret must be a string or null")

regenerate_identity = bool(data.get("regenerate_identity", False))

raw_power_limits = data.get("gpu_power_limits")
has_gpu_power_limits = False
pl_path = Path(
    os.environ.get("MLGATE_POWER_LIMIT_CONFIG", "/etc/mlgate/power-limit.json")
)
if raw_power_limits is not None:
    if not isinstance(raw_power_limits, dict):
        raise SystemExit("gpu_power_limits must be a mapping or null")
    validated_limits: dict[str, int] = {}
    for raw_gt, raw_w in raw_power_limits.items():
        if not isinstance(raw_gt, str) or not raw_gt.strip():
            raise SystemExit(f"Invalid GPU type in gpu_power_limits: {raw_gt!r}")
        if not isinstance(raw_w, int) or isinstance(raw_w, bool) or raw_w < 1:
            raise SystemExit(f"Invalid watts in gpu_power_limits[{raw_gt!r}]: {raw_w!r}")
        validated_limits[raw_gt.strip()] = raw_w
    if validated_limits:
        pl_path.parent.mkdir(parents=True, exist_ok=True)
        pl_fd, pl_tmp_name = tempfile.mkstemp(
            prefix=".power-limit-", dir=str(pl_path.parent)
        )
        pl_tmp_path = Path(pl_tmp_name)
        try:
            os.chmod(pl_tmp_path, 0o644)
            with os.fdopen(pl_fd, "w", encoding="utf-8") as fh:
                json.dump({"limits": validated_limits}, fh, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(pl_tmp_path, 0o644)
            os.replace(pl_tmp_path, pl_path)
            has_gpu_power_limits = True
        except BaseException:
            pl_tmp_path.unlink(missing_ok=True)
            raise
    else:
        pl_path.unlink(missing_ok=True)
else:
    pl_path.unlink(missing_ok=True)

has_smb_secret = False
if isinstance(smb_secret, str) and smb_secret != "":
    cred_path = Path("/root/.nas-credentials")
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nas-cred-", dir=str(cred_path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"username={username}\npassword={smb_secret}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, cred_path)
        has_smb_secret = True
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

lines = [
    f"USERNAME={shlex.quote(username)}",
    f"TARGET_UID={uid}",
    f"IMAGE={shlex.quote(image)}",
    f"SMB_IP={shlex.quote(smb_ip)}",
    f"HAS_SMB_SECRET={'1' if has_smb_secret else '0'}",
    f"HAS_GPU_POWER_LIMITS={'1' if has_gpu_power_limits else '0'}",
    f"REGENERATE_IDENTITY={'1' if regenerate_identity else '0'}",
]
env_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF

# shellcheck disable=SC1090
source "$TMP_ENV"
rm -f "$TMP_ENV"

# 1. Align user/group UID & GID (20000..59999)
IDENTITY_CHANGED=0
if ! getent group "$USERNAME" >/dev/null 2>&1; then
    groupadd -g "$TARGET_UID" "$USERNAME"
    IDENTITY_CHANGED=1
else
    cur_gid="$(getent group "$USERNAME" | cut -d: -f3)"
    if [[ "$cur_gid" != "$TARGET_UID" ]]; then
        groupmod -o -g "$TARGET_UID" "$USERNAME"
        IDENTITY_CHANGED=1
    fi
fi

if ! id -u "$USERNAME" >/dev/null 2>&1; then
    useradd -m -u "$TARGET_UID" -g "$TARGET_UID" -s /bin/bash "$USERNAME"
    IDENTITY_CHANGED=1
else
    cur_uid="$(id -u "$USERNAME")"
    cur_ugid="$(id -g "$USERNAME")"
    if [[ "$cur_uid" != "$TARGET_UID" || "$cur_ugid" != "$TARGET_UID" ]]; then
        usermod -o -u "$TARGET_UID" -g "$TARGET_UID" "$USERNAME"
        IDENTITY_CHANGED=1
    fi
fi

HOME_DIR="/home/${USERNAME}"
TARGET_GID="$TARGET_UID"

sync_home_ownership() {
    local target_gid="${TARGET_GID:-$TARGET_UID}"
    local need_chown="$IDENTITY_CHANGED"
    if [[ ! -d "$HOME_DIR" ]]; then
        mkdir -p "$HOME_DIR"
        need_chown=1
    else
        local cur_owner
        cur_owner="$(stat -c '%u:%g' "$HOME_DIR" 2>/dev/null || true)"
        if [[ "$cur_owner" != "${TARGET_UID}:${target_gid}" ]]; then
            need_chown=1
        fi
    fi
    if [[ "$need_chown" == "1" ]]; then
        chown "${TARGET_UID}:${target_gid}" "$HOME_DIR"
        find "$HOME_DIR" -xdev -not -uid "$TARGET_UID" -exec chown -h "${TARGET_UID}:${target_gid}" {} + 2>/dev/null || true
    fi
}

sync_home_ownership

# 2. Configure passwordless sudo
SUDOERS_PATH="/etc/sudoers.d/90-mlgate-user"
DESIRED_SUDOERS="${USERNAME} ALL=(ALL) NOPASSWD: ALL"
if [[ ! -f "$SUDOERS_PATH" ]] \
    || [[ "$(cat "$SUDOERS_PATH" 2>/dev/null || true)" != "$DESIRED_SUDOERS" ]] \
    || [[ "$(stat -c '%a' "$SUDOERS_PATH" 2>/dev/null || true)" != "440" ]]; then
    SUDOERS_TMP="$(mktemp /etc/sudoers.d/.90-mlgate-user.XXXXXX)"
    printf '%s\n' "$DESIRED_SUDOERS" > "$SUDOERS_TMP"
    chmod 0440 "$SUDOERS_TMP"
    if command -v visudo >/dev/null 2>&1; then
        visudo -cf "$SUDOERS_TMP" >/dev/null
    fi
    mv -f "$SUDOERS_TMP" "$SUDOERS_PATH"
fi

# 3. Supplementary groups for GPU/Docker workloads
USER_GROUPS=" $(id -Gn "$USERNAME" 2>/dev/null || true) "
MISSING_GROUPS=()
for grp in docker render video; do
    if getent group "$grp" >/dev/null 2>&1 && [[ "$USER_GROUPS" != *" $grp "* ]]; then
        MISSING_GROUPS+=("$grp")
    fi
done
if [[ "${#MISSING_GROUPS[@]}" -gt 0 ]]; then
    OLD_IFS="$IFS"
    IFS=,
    usermod -aG "${MISSING_GROUPS[*]}" "$USERNAME"
    IFS="$OLD_IFS"
fi

# 4. Preserve SSH host keys across Proxmox cloud-init instance-id changes,
#    and regenerate machine-id / SSH host keys only after /clone -> first /start
ensure_preserve_ssh_hostkeys() {
    local cloud_cfg_dir="${MLGATE_CLOUD_CFG_DIR:-/etc/cloud/cloud.cfg.d}"
    if [[ ! -d "$cloud_cfg_dir" ]]; then
        return 0
    fi
    local target_cfg="${cloud_cfg_dir}/99-mlgate-ssh-hostkeys.cfg"
    local desired_cfg
    desired_cfg="$(printf '%s\n' \
        '#cloud-config' \
        '# Managed by ml-gate: preserve SSH host keys across Proxmox cloud-init instance-id changes' \
        'ssh_deletekeys: false')"
    if [[ -f "$target_cfg" ]] \
        && [[ "$(cat "$target_cfg" 2>/dev/null || true)" == "$desired_cfg" ]] \
        && [[ "$(stat -c '%a' "$target_cfg" 2>/dev/null || true)" == "644" ]]; then
        return 0
    fi
    local tmp_cfg
    tmp_cfg="$(mktemp "${cloud_cfg_dir}/.99-mlgate-ssh-hostkeys.XXXXXX")"
    printf '%s\n' "$desired_cfg" > "$tmp_cfg"
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$target_cfg"
}

ensure_preserve_ssh_hostkeys

if [[ "$REGENERATE_IDENTITY" == "1" ]]; then
    rm -f /etc/machine-id /var/lib/dbus/machine-id
    systemd-machine-id-setup
    if [[ -d /var/lib/dbus ]]; then
        ln -sf /etc/machine-id /var/lib/dbus/machine-id
    fi
    rm -f /etc/ssh/ssh_host_*
    ssh-keygen -A
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || true
fi

# 5. Apply configured GPU power limits immediately on startup
if [[ "$HAS_GPU_POWER_LIMITS" == "1" ]]; then
    if [[ ! -x /usr/local/sbin/mlgate-gpu-power-limit ]]; then
        echo "mlgate-gpu-power-limit is missing or not executable" >&2
        exit 1
    fi
    /usr/local/sbin/mlgate-gpu-power-limit --apply
fi

FSTAB_CHANGED=0
upsert_fstab() {
    local mountpoint="$1"
    local entry="$2"
    local fstab_path="${MLGATE_FSTAB_PATH:-/etc/fstab}"
    if [[ -f "$fstab_path" ]] && grep -Fxq "$entry" "$fstab_path"; then
        return 0
    fi
    local fstab_dir
    fstab_dir="$(dirname "$fstab_path")"
    local tmp_fstab
    tmp_fstab="$(mktemp "${fstab_dir}/.fstab.XXXXXX")"
    python3 - "$mountpoint" "$entry" "$fstab_path" "$tmp_fstab" <<'PYEOF'
import sys
from pathlib import Path

mountpoint, entry, src_path, dst_path = sys.argv[1:5]
src = Path(src_path)
lines = src.read_text(encoding="utf-8").splitlines() if src.is_file() else []
kept = []
for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#"):
        parts = stripped.split()
        if len(parts) >= 2 and parts[1] == mountpoint:
            continue
    kept.append(line)
kept.append(entry)
Path(dst_path).write_text("\n".join(kept) + "\n", encoding="utf-8")
PYEOF
    chmod 0644 "$tmp_fstab"
    mv -f "$tmp_fstab" "$fstab_path"
    FSTAB_CHANGED=1
}

find_scsi_disk() {
    local scsi_idx="$1"
    local by_id="/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi${scsi_idx}"
    if [[ -b "$by_id" ]]; then
        readlink -f "$by_id"
        return 0
    fi
    local dev_path
    dev_path="$(lsblk -ndo PATH,HCTL 2>/dev/null | awk -v idx="$scsi_idx" '$2 ~ (":0:0:" idx "$") {print $1; exit}')"
    if [[ -n "$dev_path" && -b "$dev_path" ]]; then
        echo "$dev_path"
        return 0
    fi
    return 1
}

mount_extra_ext4() {
    local scsi_idx="$1"
    local dir_name="$2"
    local dev=""
    if ! dev="$(find_scsi_disk "$scsi_idx")"; then
        return 0
    fi
    if ! blkid -o value -s TYPE "$dev" >/dev/null 2>&1; then
        # Pack metadata at the start of the disk and skip full-device discard/journal
        # zeroing so multi-TB LVM-thin/ZFS volumes format in seconds without triggering
        # thousands of zero-filled thin chunks.
        mkfs.ext4 -F -m 1 -O sparse_super2 \
            -E lazy_itable_init=1,lazy_journal_init=1,nodiscard,packed_meta_blocks=1 \
            "$dev"
    fi
    local uuid
    uuid="$(blkid -o value -s UUID "$dev")"
    local mnt="${HOME_DIR}/${dir_name}"
    if ! mountpoint -q "$mnt"; then
        mkdir -p "$mnt"
        chown root:root "$mnt"
        chmod 0555 "$mnt"
    fi
    upsert_fstab "$mnt" "UUID=${uuid} ${mnt} ext4 defaults,nofail,discard 0 2"
    if ! mountpoint -q "$mnt"; then
        mount "$mnt"
    fi
    chown "${TARGET_UID}:${TARGET_UID}" "$mnt"
    chmod 0755 "$mnt"
}

mount_extra_ext4 1 "fast"
mount_extra_ext4 2 "hdd"

if [[ "$HAS_SMB_SECRET" == "1" && -n "$SMB_IP" ]]; then
    cifs_nls=""
    if modprobe nls_utf8 >/dev/null 2>&1; then
        cifs_nls=",iocharset=utf8"
    fi
    for share in nas datasets; do
        mnt="${HOME_DIR}/${share}"
        if ! mountpoint -q "$mnt"; then
            mkdir -p "$mnt"
            chown root:root "$mnt"
            chmod 0555 "$mnt"
        fi
        upsert_fstab "$mnt" "//${SMB_IP}/${share} ${mnt} cifs credentials=/root/.nas-credentials,uid=${TARGET_UID},gid=${TARGET_UID}${cifs_nls},_netdev,nofail,x-systemd.automount 0 0"
    done
    if [[ "$FSTAB_CHANGED" == "1" ]]; then
        systemctl daemon-reload || true
    fi
    for share in nas datasets; do
        mnt="${HOME_DIR}/${share}"
        for _ in 1 2 3; do
            if mountpoint -q "$mnt" || mount "$mnt"; then
                break
            fi
            sleep 1
        done
    done
fi

write_home_guide() {
    local fast_status="なし"
    local hdd_status="なし"
    local nas_status="未設定"
    local datasets_status="未設定"

    if mountpoint -q "${HOME_DIR}/fast"; then
        fast_status="利用可能"
    fi
    if mountpoint -q "${HOME_DIR}/hdd"; then
        hdd_status="利用可能"
    fi
    if mountpoint -q "${HOME_DIR}/nas"; then
        nas_status="利用可能"
    elif [[ "$HAS_SMB_SECRET" == "1" && -n "$SMB_IP" ]]; then
        nas_status="自動マウント設定済み"
    fi
    if mountpoint -q "${HOME_DIR}/datasets"; then
        datasets_status="利用可能"
    elif [[ "$HAS_SMB_SECRET" == "1" && -n "$SMB_IP" ]]; then
        datasets_status="自動マウント設定済み"
    fi

    local tmp_guide
    tmp_guide="$(mktemp "${HOME_DIR}/.README.txt.XXXXXX")"
    if ! (
        set -euo pipefail
        printf '# ML VM ガイド (%s / %s / 自動生成)\n\n' "$USERNAME" "$IMAGE"
        cat <<'EOF'
  ~ (/)      : OS・コード (/destroy で消える / /clone で複製)
EOF
        printf '  ~/fast     : 高速 SSD (/destroy で消える / /clone は空) [%s]\n' "$fast_status"
        printf '  ~/hdd      : 大容量 HDD (/destroy で消える / /clone は空) [%s]\n' "$hdd_status"
        printf '  ~/nas      : 個人用永続 NAS (常に残る / 複数 VM 共有可) [%s]\n' "$nas_status"
        printf '  ~/datasets : 共有データセット (常に残る / 編集削除は本人のみ) [%s]\n\n' "$datasets_status"
        cat <<'EOF'
* 重要な成果物は ~/nas へ保存。sudo / apt / Docker / reboot 利用可。
EOF
        if [[ "$IMAGE" == "desktop" ]]; then
            cat <<'EOF'
* GUI (RDP / Sunshine) のパスワード確認・再発行は Discord の /desktop。
EOF
        fi
        if [[ "$HAS_GPU_POWER_LIMITS" == "1" ]]; then
            cat <<'EOF'
* GPU 電力制限が適用・監視されています (制限値は変更不可)。
EOF
        fi
        cat <<'EOF'
* コマンド・詳細: #readme / https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md
EOF
    ) > "$tmp_guide"; then
        rm -f "$tmp_guide"
        return 1
    fi

    chmod 0644 "$tmp_guide"
    chown "${TARGET_UID}:${TARGET_UID}" "$tmp_guide"
    mv -f "$tmp_guide" "${HOME_DIR}/README.txt"
}

write_home_guide
