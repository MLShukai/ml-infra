"""Optional local storage provisioning deploy (secondary /home SSD and named volumes)."""

from __future__ import annotations

import io
import json
import shlex
from collections.abc import Sequence

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server

from mlgate_core.types import StorageConfigDef, StorageVolumeDef

_ALLOWED_FSTYPES: frozenset[str] = frozenset({"ext4", "xfs", "btrfs"})
_MKFS_COMMANDS: dict[str, str] = {
    "ext4": "mkfs.ext4 -F",
    "xfs": "mkfs.xfs -f",
    "btrfs": "mkfs.btrfs -f",
}
_FSTYPE_PACKAGES: dict[str, str] = {
    "xfs": "xfsprogs",
    "btrfs": "btrfs-progs",
}


def _normalize_nas_mount_point(nas_mount_point: str) -> str:
    if (
        not nas_mount_point.startswith("/")
        or nas_mount_point.startswith("//")
        or nas_mount_point == "/"
        or "\x00" in nas_mount_point
        or "{" in nas_mount_point
        or "}" in nas_mount_point
        or any(seg in {".", ".."} for seg in nas_mount_point.split("/"))
    ):
        raise ValueError(f"Invalid nas_mount_point: {nas_mount_point!r}")
    cleaned = nas_mount_point.rstrip("/")
    if not cleaned:
        raise ValueError(f"Invalid nas_mount_point: {nas_mount_point!r}")
    return cleaned


def render_storage_json(
    volumes: Sequence[StorageVolumeDef] = (),
    *,
    include_nas_links: bool = False,
    nas_mount_point: str = "/nas",
) -> str:
    """Render ``/etc/mlgate/storage.json`` consumed by the machine-side ``mlgate`` agent."""
    clean_nas = _normalize_nas_mount_point(nas_mount_point)
    entries: list[dict[str, object]] = []
    if include_nas_links:
        entries.append(
            {
                "name": "nas",
                "target": f"{clean_nas}/users/{{user}}",
                "managed_local": False,
            }
        )
        entries.append(
            {
                "name": "datasets",
                "target": f"{clean_nas}/datasets",
                "managed_local": False,
            }
        )
    for vol in volumes:
        clean_mp = vol.mountpoint.rstrip("/")
        entries.append(
            {
                "name": vol.name,
                "target": f"{clean_mp}/users/{{user}}",
                "managed_local": True,
            }
        )
    return json.dumps({"volumes": entries}, indent=2) + "\n"


def render_fstab_entry(uuid: str, mountpoint: str, fstype: str) -> str:
    """Render a UUID-based ``/etc/fstab`` entry for a local storage filesystem."""
    cleaned_uuid = uuid.strip()
    cleaned_mp = mountpoint.strip()
    cleaned_fs = fstype.strip()
    if not cleaned_uuid:
        raise ValueError("uuid must be non-empty")
    if not cleaned_mp.startswith("/"):
        raise ValueError(f"mountpoint must be an absolute path: {mountpoint!r}")
    if cleaned_fs not in _ALLOWED_FSTYPES:
        raise ValueError(f"Unsupported storage fstype: {fstype!r}")
    return f"UUID={cleaned_uuid} {cleaned_mp} {cleaned_fs} defaults,nofail 0 2"


def select_storage_packages(storage: StorageConfigDef | None) -> list[str]:
    """Return required filesystem userspace packages (e.g. ``xfsprogs``, ``btrfs-progs``)."""
    if storage is None:
        return []
    fstypes: list[str] = []
    if storage.home is not None:
        fstypes.append(storage.home.fstype)
    for vol in storage.volumes:
        fstypes.append(vol.fstype)

    packages: list[str] = []
    for fs in fstypes:
        pkg = _FSTYPE_PACKAGES.get(fs)
        if pkg is not None and pkg not in packages:
            packages.append(pkg)
    return packages


def render_device_provision_script(
    *,
    device: str,
    mountpoint: str,
    fstype: str,
    is_home: bool,
    admin_user: str = "gop",
) -> str:
    """Render an idempotent POSIX sh script to verify, format, and mount a block device."""
    cleaned_dev = device.strip()
    cleaned_mp = "/home" if is_home else mountpoint.strip()
    cleaned_fs = fstype.strip()
    cleaned_admin = admin_user.strip()

    if not cleaned_dev.startswith("/dev/"):
        raise ValueError(f"device must start with /dev/: {device!r}")
    if not cleaned_mp.startswith("/"):
        raise ValueError(f"mountpoint must be an absolute path: {mountpoint!r}")
    if cleaned_fs not in _ALLOWED_FSTYPES:
        raise ValueError(f"Unsupported storage fstype: {fstype!r}")
    if not cleaned_admin or any(ch.isspace() or ch == "/" for ch in cleaned_admin):
        raise ValueError(f"Invalid admin_user: {admin_user!r}")

    mkfs_cmd = _MKFS_COMMANDS[cleaned_fs]
    q_dev = shlex.quote(cleaned_dev)
    q_mp = shlex.quote(cleaned_mp)
    q_fs = shlex.quote(cleaned_fs)
    q_admin = shlex.quote(cleaned_admin)

    common_header = f"""set -eu
TARGET_DEVICE={q_dev}
TARGET_MOUNTPOINT={q_mp}
TARGET_FSTYPE={q_fs}
ADMIN_USER={q_admin}

REAL_DEV=$(readlink -f "$TARGET_DEVICE")
if [ -z "$REAL_DEV" ] || [ ! -b "$REAL_DEV" ]; then
  echo "Target device is not a block device: $TARGET_DEVICE ($REAL_DEV)" >&2
  exit 1
fi

_collect_related_devs() {{
  local seed canon line resolved
  seed="$1"
  canon=$(readlink -f "$seed" 2>/dev/null || true)
  if [ -n "$canon" ]; then
    printf '%s\\n' "$canon"
  fi
  for line in $(lsblk -nrpo NAME "$seed" 2>/dev/null || true) $(lsblk -nsrpo NAME "$seed" 2>/dev/null || true) $(lsblk -nrpo PKNAME "$seed" 2>/dev/null || true); do
    [ -n "$line" ] || continue
    resolved=$(readlink -f "$line" 2>/dev/null || printf '%s' "$line")
    printf '%s\\n' "$resolved"
  done
}}

PROTECTED_SOURCES=$(
  {{
    findmnt -n -o SOURCE / 2>/dev/null || true
    findmnt -n -o SOURCE /boot 2>/dev/null || true
    findmnt -n -o SOURCE /boot/efi 2>/dev/null || true
    swapon --show=NAME --noheadings 2>/dev/null || true
  }} | sed 's/\\[.*\\]$//' | sort -u
)

PROTECTED_DEVS=$(
  for src in $PROTECTED_SOURCES; do
    [ -b "$src" ] || continue
    _collect_related_devs "$src"
  done | sort -u
)

TARGET_RELATED=$(_collect_related_devs "$REAL_DEV" | sort -u)
for tdev in $TARGET_RELATED; do
  if printf '%s\\n' "$PROTECTED_DEVS" | grep -Fxq "$tdev"; then
    echo "Refusing to format or mount protected OS device: $REAL_DEV (shares backing device $tdev with OS)" >&2
    exit 1
  fi
done

CUR_FSTYPE=$(blkid -o value -s TYPE "$REAL_DEV" || true)
if [ -n "$CUR_FSTYPE" ]; then
  if [ "$CUR_FSTYPE" != "$TARGET_FSTYPE" ]; then
    echo "Filesystem mismatch on $REAL_DEV: found '$CUR_FSTYPE', expected '$TARGET_FSTYPE'" >&2
    exit 1
  fi
else
  {mkfs_cmd} "$REAL_DEV"
fi

DEV_UUID=$(blkid -o value -s UUID "$REAL_DEV" || true)
if [ -z "$DEV_UUID" ]; then
  echo "Failed to read UUID for $REAL_DEV" >&2
  exit 1
fi

_update_fstab() {{
  local uuid mp fs entry tmp_fstab
  uuid="$1"
  mp="$2"
  fs="$3"
  entry="UUID=${{uuid}} ${{mp}} ${{fs}} defaults,nofail 0 2"
  tmp_fstab=$(mktemp /etc/fstab.mlgate.XXXXXX)
  chmod 0644 "$tmp_fstab"
  if [ -f /etc/fstab ]; then
    awk -v uuid_spec="UUID=${{uuid}}" -v mp="$mp" '
      /^[[:space:]]*#/ || /^[[:space:]]*$/ {{ print; next }}
      $1 == uuid_spec || $2 == mp {{ next }}
      {{ print }}
    ' /etc/fstab > "$tmp_fstab"
  fi
  printf '%s\\n' "$entry" >> "$tmp_fstab"
  mv -f "$tmp_fstab" /etc/fstab
}}
"""

    if is_home:
        mount_section = """CUR_HOME_UUID=$(findmnt -n -o UUID /home || true)
if [ -n "$CUR_HOME_UUID" ] && [ "$CUR_HOME_UUID" != "$DEV_UUID" ]; then
  echo "/home is already mounted with UUID=$CUR_HOME_UUID (expected $DEV_UUID); refusing to stack mounts" >&2
  exit 1
fi

if [ "$CUR_HOME_UUID" != "$DEV_UUID" ]; then
  STAGE_DIR="/run/mlgate-home-stage"
  trap 'umount /run/mlgate-home-stage 2>/dev/null || true; rmdir /run/mlgate-home-stage 2>/dev/null || true' EXIT
  mkdir -p "$STAGE_DIR"
  mount "$REAL_DEV" "$STAGE_DIR"
  cp -a --update=none /home/. "$STAGE_DIR/"
  umount "$STAGE_DIR"
  rmdir "$STAGE_DIR" 2>/dev/null || true
  _update_fstab "$DEV_UUID" /home "$TARGET_FSTYPE"
  systemctl daemon-reload
  mount /home
else
  _update_fstab "$DEV_UUID" /home "$TARGET_FSTYPE"
  systemctl daemon-reload
fi

mountpoint -q /home
test -s "/home/${ADMIN_USER}/.ssh/authorized_keys"
"""
    else:
        mount_section = """mkdir -p "$TARGET_MOUNTPOINT"
chmod 0755 "$TARGET_MOUNTPOINT"
_update_fstab "$DEV_UUID" "$TARGET_MOUNTPOINT" "$TARGET_FSTYPE"
systemctl daemon-reload
if ! mountpoint -q "$TARGET_MOUNTPOINT"; then
  mount "$TARGET_MOUNTPOINT"
fi
mountpoint -q "$TARGET_MOUNTPOINT"
mkdir -p "${TARGET_MOUNTPOINT}/users"
chown root:root "${TARGET_MOUNTPOINT}/users"
chmod 0755 "${TARGET_MOUNTPOINT}/users"
"""

    return common_header + "\n" + mount_section


@deploy("Configure optional local storage (secondary /home SSD and named volumes)")
def deploy_storage(
    *,
    storage: StorageConfigDef | None = None,
    admin_user: str = "gop",
    include_nas_links: bool = False,
    nas_mount_point: str = "/nas",
) -> None:
    """Safely format, mount, and register local storage devices on a machine."""
    if storage is not None:
        fs_packages = select_storage_packages(storage)
        if fs_packages:
            apt.packages(packages=fs_packages, update=True, cache_time=3600)

        if storage.home is not None:
            server.shell(
                commands=[
                    render_device_provision_script(
                        device=storage.home.device,
                        mountpoint="/home",
                        fstype=storage.home.fstype,
                        is_home=True,
                        admin_user=admin_user,
                    )
                ]
            )

        for vol in storage.volumes:
            server.shell(
                commands=[
                    render_device_provision_script(
                        device=vol.device,
                        mountpoint=vol.mountpoint,
                        fstype=vol.fstype,
                        is_home=False,
                        admin_user=admin_user,
                    )
                ]
            )

    files.directory(path="/etc/mlgate", user="root", group="root", mode="0755")
    files.put(
        src=io.StringIO(
            render_storage_json(
                storage.volumes if storage is not None else (),
                include_nas_links=include_nas_links,
                nas_mount_point=nas_mount_point,
            )
        ),
        dest="/etc/mlgate/storage.json",
        user="root",
        group="root",
        mode="0644",
    )
