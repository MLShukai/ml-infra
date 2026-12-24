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
if not re.fullmatch(r"[a-z][a-z0-9_-]{1,20}", username):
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
if ! getent group "$USERNAME" >/dev/null 2>&1; then
    groupadd -g "$TARGET_UID" "$USERNAME"
else
    cur_gid="$(getent group "$USERNAME" | cut -d: -f3)"
    if [[ "$cur_gid" != "$TARGET_UID" ]]; then
        groupmod -o -g "$TARGET_UID" "$USERNAME"
    fi
fi

if ! id -u "$USERNAME" >/dev/null 2>&1; then
    useradd -m -u "$TARGET_UID" -g "$TARGET_UID" -s /bin/bash "$USERNAME"
else
    cur_uid="$(id -u "$USERNAME")"
    cur_ugid="$(id -g "$USERNAME")"
    if [[ "$cur_uid" != "$TARGET_UID" || "$cur_ugid" != "$TARGET_UID" ]]; then
        usermod -o -u "$TARGET_UID" -g "$TARGET_UID" "$USERNAME"
    fi
fi

HOME_DIR="/home/${USERNAME}"
mkdir -p "$HOME_DIR"
chown "${TARGET_UID}:${TARGET_UID}" "$HOME_DIR"
find "$HOME_DIR" -xdev -not -uid "$TARGET_UID" -exec chown -h "${TARGET_UID}:${TARGET_UID}" {} + 2>/dev/null || true

# 2. Configure passwordless sudo
SUDOERS_TMP="$(mktemp /etc/sudoers.d/.90-mlgate-user.XXXXXX)"
printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$USERNAME" > "$SUDOERS_TMP"
chmod 0440 "$SUDOERS_TMP"
if command -v visudo >/dev/null 2>&1; then
    visudo -cf "$SUDOERS_TMP" >/dev/null
fi
mv -f "$SUDOERS_TMP" /etc/sudoers.d/90-mlgate-user

# 3. Supplementary groups for GPU/Docker workloads
for grp in docker render video; do
    if getent group "$grp" >/dev/null 2>&1; then
        usermod -aG "$grp" "$USERNAME"
    fi
done

# 4. Regenerate machine-id and SSH host keys after /clone -> first /start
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

upsert_fstab() {
    local mountpoint="$1"
    local entry="$2"
    local tmp_fstab
    tmp_fstab="$(mktemp /etc/.fstab.XXXXXX)"
    python3 - "$mountpoint" "$entry" /etc/fstab "$tmp_fstab" <<'PYEOF'
import sys
from pathlib import Path

mountpoint, entry, src_path, dst_path = sys.argv[1:5]
lines = Path(src_path).read_text(encoding="utf-8").splitlines()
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
    mv -f "$tmp_fstab" /etc/fstab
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
    systemctl daemon-reload || true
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
    local fast_status="このノードにはなし"
    local hdd_status="このノードにはなし"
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
        cat <<'EOF'
========================================================================
ML VM クイックガイド (ml-gate)
========================================================================
EOF
        printf 'ユーザー: %s / イメージ: %s\n\n' "$USERNAME" "$IMAGE"

        cat <<'EOF'
[1] ホーム直下のディレクトリとデータの寿命
------------------------------------------------------------------------
  ~ (/)        : OS・コード・仮想環境・Docker イメージ
                 [/shutdown: 残る | /clone: コピー | /destroy: 消える]
EOF
        printf '  ~/fast       : 高速追加 SSD（展開済みデータ向け） [%s]\n' "$fast_status"
        printf '                 [/shutdown: 残る | /clone: 空で作成 | /destroy: 消える]\n'
        printf '  ~/hdd        : 大容量 HDD（ログ・一時保存向け） [%s]\n' "$hdd_status"
        printf '                 [/shutdown: 残る | /clone: 空で作成 | /destroy: 消える]\n'
        printf '  ~/nas        : 自分専用の永続 NAS（複数 VM 共有可） [%s]\n' "$nas_status"
        printf '                 [/shutdown: 残る | /clone: 共有 | /destroy: 残る]\n'
        printf '  ~/datasets   : 全員共有のデータセット置き場 [%s]\n' "$datasets_status"
        printf '                 (全員読取・追加可 / 変更・削除は配置本人のみ / 常に残る)\n\n'
        cat <<'EOF'
* 消えて困るコード・チェックポイント・成果物は ~/nas に保存してください
  （日次スナップショットで保護されています）。
* ローカル領域 (~ / ~/fast / ~/hdd) は実使用量のみ消費する薄型割当です。
  使用量は Discord の /status mine で確認できます。

[2] この VM の環境と注意事項
------------------------------------------------------------------------
* OS / 権限   : Debian 13。sudo (パスワードなし)・apt・Docker・sudo reboot が
                自由に使えます。
* 導入済み    : GPU ドライバ (nvidia-smi / amd-smi, rocm-smi) / Docker (GPU 対応) /
                uv / git / git-lfs / tmux / vim / htop / nvtop / rsync / jq
EOF
        if [[ "$IMAGE" == "desktop" ]]; then
            cat <<'EOF'
* GUI 環境    : desktop イメージ (GNOME / RDP / Sunshine) 対応。
                接続パスワード確認・再発行は Discord で /desktop <VM名>
EOF
        fi
        if [[ "$HAS_GPU_POWER_LIMITS" == "1" ]]; then
            cat <<'EOF'
* GPU 電力制限: この VM には電源保護のため GPU 電力制限が自動適用・監視されて
                います。nvidia-smi -pl 等で制限値を変更しないでください。
EOF
        fi
        cat <<'EOF'

[3] よく使う Discord コマンド
------------------------------------------------------------------------
  /status mine                   自分の VM 一覧・残り期限・ディスク使用量を確認
  /shutdown <VM名>               環境と固定 IP を残して GPU 返却 (sudo poweroff でも可)
  /start <VM名> [期間] [flavor]  停止中の VM を再開
  /extend <VM名> <期間>          稼働中の期限を延長 (例: 1d)
  /clone <元VM名> [新VM名]       停止中 VM の / を複製 (~/fast・~/hdd は空)
  /destroy <VM名>                VM とローカル領域を破棄 (上限 5 台 / ~/nas は残る)
EOF
        if [[ "$IMAGE" == "desktop" ]]; then
            printf '  /desktop <VM名>                GUI 一時パスワードを確認・再発行\n'
        fi
        cat <<'EOF'

[4] 詳細ガイド
------------------------------------------------------------------------
SSH / VSCode / RDP・Sunshine / トラブル対応:
  https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md

※ このファイルは VM 起動時に ml-gate により自動生成されます。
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
