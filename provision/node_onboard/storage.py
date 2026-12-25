"""3-tier storage setup (``fast`` ZFS / ``hdd`` LVM-thin) with OS-device safety guard."""

import json
import posixpath
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from mlgate_core.errors import ExternalServiceError, StateError
from mlgate_core.machines import ExtraPoolDef, ExtraPoolName, NodeDef
from provision.node_onboard.ssh import SshRunner, run_checked

type RealpathFn = Callable[[str], str]

_PART_SUFFIX_RE = re.compile(r"^(?:/dev/(?:nvme\d+n\d+|mmcblk\d+|loop\d+))p\d+$")
_SCSI_PART_RE = re.compile(r"^(/dev/(?:sd|vd|hd|xvd)[a-z]+)\d+$")
_BY_ID_PART_RE = re.compile(r"^(/dev/disk/by-[^/]+/.+)-part\d+$")

_MIB = 1024 * 1024
_LVM_EXTENT_MIB = 4
_LVMTHIN_SAFETY_MIB = 128
_LVMTHIN_MIN_META_MIB = 1024
_LVMTHIN_MAX_META_MIB = 16 * 1024
_LVMTHIN_SMALL_VG_THRESHOLD_MIB = 8 * 1024


@dataclass(frozen=True, slots=True)
class LvmThinLayout:
    """Computed LVM thin-pool data and metadata LV sizes in MiB."""

    data_mib: int
    metadata_mib: int


def compute_lvmthin_layout(vg_free_bytes: int) -> LvmThinLayout:
    """Compute Proxmox-compatible LVM thin-pool data and metadata sizes.

    Mirrors ``PVE::API2::Disks::LVMThin`` sizing: reserves 1% for metadata
    (clamped to 1 GiB..16 GiB on production disks >= 8 GiB, or 4 MiB..1 GiB
    on smaller test disks) and subtracts 3x metadata (``tmeta`` + ``pmspare``
    + ``lvconvert --repair`` headroom) so multi-TB HDD pools avoid oversized
    8 MiB chunks while keeping repair capacity in the VG.
    """
    vg_free_mib = vg_free_bytes // _MIB
    if vg_free_mib < 4 * _LVM_EXTENT_MIB:
        raise StateError(
            f"LVM VG free space ({vg_free_bytes} bytes) is too small for a thin pool"
        )

    if vg_free_mib >= _LVMTHIN_SMALL_VG_THRESHOLD_MIB:
        usable_mib = vg_free_mib - _LVMTHIN_SAFETY_MIB
        raw_meta_mib = max(
            _LVMTHIN_MIN_META_MIB,
            min(_LVMTHIN_MAX_META_MIB, usable_mib // 100),
        )
    else:
        usable_mib = vg_free_mib
        raw_meta_mib = max(
            _LVM_EXTENT_MIB,
            min(_LVMTHIN_MIN_META_MIB, usable_mib // 100),
        )

    metadata_mib = max(
        _LVM_EXTENT_MIB, (raw_meta_mib // _LVM_EXTENT_MIB) * _LVM_EXTENT_MIB
    )
    data_mib = ((usable_mib - 3 * metadata_mib) // _LVM_EXTENT_MIB) * _LVM_EXTENT_MIB
    if data_mib <= 0:
        raise StateError(
            f"LVM VG free space ({vg_free_bytes} bytes) is too small for a thin pool"
        )
    return LvmThinLayout(data_mib=data_mib, metadata_mib=metadata_mib)


@dataclass(frozen=True, slots=True)
class _LsblkNode:
    path: str
    name: str
    kname: str
    pkname: str | None
    dev_type: str
    fstype: str | None
    mountpoints: tuple[str, ...]
    parent_path: str | None


def _norm_dev(path: str) -> str:
    return posixpath.normpath(path.strip())


def _disk_stem(dev_path: str) -> str:
    """Strip common Linux partition suffixes to infer the parent disk path."""
    norm = _norm_dev(dev_path)
    if _BY_ID_PART_RE.match(norm):
        return _BY_ID_PART_RE.sub(r"\1", norm)
    if _PART_SUFFIX_RE.match(norm):
        return re.sub(r"p\d+$", "", norm)
    m = _SCSI_PART_RE.match(norm)
    if m:
        return m.group(1)
    return norm


def _flatten_lsblk(
    lsblk_data: Mapping[str, object],
) -> tuple[dict[str, _LsblkNode], dict[str, list[str]]]:
    nodes: dict[str, _LsblkNode] = {}
    children_by_parent: dict[str, list[str]] = {}

    def _visit(raw_entry: Mapping[str, object], parent_path: str | None) -> None:
        raw_name = str(raw_entry.get("name") or "").strip()
        raw_kname = str(raw_entry.get("kname") or raw_name).strip()
        raw_path = str(raw_entry.get("path") or "").strip()
        if not raw_path and raw_kname:
            raw_path = f"/dev/{raw_kname}"
        if not raw_path:
            return
        norm_path = _norm_dev(raw_path)

        pkname_raw = raw_entry.get("pkname")
        pkname = (
            str(pkname_raw).strip()
            if isinstance(pkname_raw, str) and pkname_raw.strip()
            else None
        )
        effective_parent = parent_path
        if effective_parent is None and pkname is not None:
            effective_parent = f"/dev/{pkname}"

        raw_mounts: list[str] = []
        mp = raw_entry.get("mountpoint")
        if isinstance(mp, str) and mp.strip():
            raw_mounts.append(mp.strip())
        mps = raw_entry.get("mountpoints")
        if isinstance(mps, list):
            for item in cast(list[object], mps):
                if (
                    isinstance(item, str)
                    and item.strip()
                    and item.strip() not in raw_mounts
                ):
                    raw_mounts.append(item.strip())

        raw_fs = raw_entry.get("fstype")
        fstype = raw_fs.strip() if isinstance(raw_fs, str) and raw_fs.strip() else None
        dev_type = str(raw_entry.get("type") or "").strip().lower()

        node = _LsblkNode(
            path=norm_path,
            name=raw_name,
            kname=raw_kname,
            pkname=pkname,
            dev_type=dev_type,
            fstype=fstype,
            mountpoints=tuple(raw_mounts),
            parent_path=effective_parent,
        )
        nodes[norm_path] = node
        if raw_kname:
            nodes.setdefault(f"/dev/{raw_kname}", node)
        if effective_parent is not None:
            children_by_parent.setdefault(effective_parent, []).append(norm_path)

        raw_children = raw_entry.get("children")
        if isinstance(raw_children, list):
            for child in cast(list[object], raw_children):
                if isinstance(child, Mapping):
                    _visit(cast(Mapping[str, object], child), norm_path)

    raw_devs = lsblk_data.get("blockdevices", [])
    if isinstance(raw_devs, list):
        for item in cast(list[object], raw_devs):
            if isinstance(item, Mapping):
                _visit(cast(Mapping[str, object], item), None)

    return nodes, children_by_parent


def _collect_lineage(
    dev_path: str,
    nodes: Mapping[str, _LsblkNode],
    children_by_parent: Mapping[str, list[str]],
) -> set[str]:
    """Return ``dev_path`` together with its ancestors and descendants."""
    norm = _norm_dev(dev_path)
    related: set[str] = {norm, _disk_stem(norm)}

    # Walk upwards
    cursor: str | None = norm
    seen_up: set[str] = set()
    while cursor is not None and cursor not in seen_up:
        seen_up.add(cursor)
        related.add(cursor)
        node = nodes.get(cursor)
        if node is None:
            break
        related.add(node.path)
        cursor = node.parent_path

    # Walk downwards from both norm and its root disk
    roots = list(related)
    queue = list(roots)
    seen_down: set[str] = set()
    while queue:
        cur = queue.pop(0)
        if cur in seen_down:
            continue
        seen_down.add(cur)
        related.add(cur)
        for child in children_by_parent.get(cur, ()):
            queue.append(child)

    # Also catch any partition nodes whose stem matches our stem
    target_stem = _disk_stem(norm)
    for path in nodes:
        if _disk_stem(path) == target_stem:
            related.add(path)

    return related


_ZPOOL_VDEV_KEYWORDS = frozenset(
    {
        "mirror",
        "raidz",
        "raidz1",
        "raidz2",
        "raidz3",
        "draid",
        "logs",
        "cache",
        "spares",
        "special",
        "dedup",
    }
)


def _parse_zpool_devices_by_pool(
    zpool_status_output: str,
    *,
    realpath_fn: RealpathFn | None = None,
) -> dict[str, set[str]]:
    """Extract backing device paths for every pool in ``zpool status [-P]`` output."""
    pools: dict[str, set[str]] = {}
    current_pool: str | None = None
    in_config = False
    for raw_line in zpool_status_output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("pool:"):
            pool_name = stripped.split(":", 1)[1].strip()
            current_pool = pool_name or None
            in_config = False
            if current_pool is not None:
                pools.setdefault(current_pool, set())
            continue
        if stripped.startswith("NAME"):
            in_config = True
            continue
        if stripped.startswith("errors:"):
            in_config = False
            continue
        if not in_config:
            continue
        token = stripped.split()[0]
        if (
            token == current_pool
            or token == "rpool"
            or token in _ZPOOL_VDEV_KEYWORDS
            or token.startswith(("mirror-", "raidz", "draid"))
        ):
            continue
        dev = _norm_dev(token if token.startswith("/") else f"/dev/{token}")
        if realpath_fn is not None:
            resolved = _norm_dev(realpath_fn(dev))
            if resolved.startswith("/dev/"):
                dev = resolved
        target_pool = current_pool or "rpool"
        pools.setdefault(target_pool, set()).add(dev)
    return pools


def parse_rpool_devices(
    zpool_status_output: str,
    *,
    realpath_fn: RealpathFn | None = None,
) -> set[str]:
    """Extract backing device paths from ``zpool status [-P] rpool`` output."""
    pools = _parse_zpool_devices_by_pool(zpool_status_output, realpath_fn=realpath_fn)
    if "rpool" in pools:
        return pools["rpool"]
    all_devs: set[str] = set()
    for devs in pools.values():
        all_devs.update(devs)
    return all_devs


def parse_blkid_devices(blkid_output: str) -> dict[str, str]:
    """Parse ``blkid`` lines into ``{device_path: line_metadata}``."""
    entries: dict[str, str] = {}
    for line in blkid_output.splitlines():
        stripped = line.strip()
        if not stripped or ":" not in stripped:
            continue
        dev, meta = stripped.split(":", 1)
        dev_path = _norm_dev(dev)
        if dev_path.startswith("/dev/"):
            entries[dev_path] = meta.strip()
    return entries


def _check_extra_disk_protected(
    target_device: str,
    install_disk: str,
    lsblk_data: Mapping[str, object],
    *,
    zpool_status_text: str = "",
    check_all_imported_pools: bool = False,
    resolved_target: str | None = None,
    resolved_install: str | None = None,
    realpath_fn: RealpathFn | None = None,
) -> tuple[str, dict[str, _LsblkNode], set[str]]:
    eff_target = _norm_dev(
        resolved_target
        or (realpath_fn(target_device) if realpath_fn is not None else target_device)
    )
    eff_install = _norm_dev(
        resolved_install
        or (realpath_fn(install_disk) if realpath_fn is not None else install_disk)
    )

    if eff_target == eff_install or _norm_dev(target_device) == _norm_dev(install_disk):
        raise StateError(
            f"Safety guard: target device '{target_device}' ({eff_target}) "
            f"resolves to install_disk '{install_disk}'"
        )

    nodes, children_by_parent = _flatten_lsblk(lsblk_data)
    target_lineage = _collect_lineage(eff_target, nodes, children_by_parent)
    target_lineage.update(_collect_lineage(target_device, nodes, children_by_parent))

    install_lineage = _collect_lineage(eff_install, nodes, children_by_parent)
    install_lineage.update(_collect_lineage(install_disk, nodes, children_by_parent))

    if target_lineage & install_lineage:
        raise StateError(
            f"Safety guard: target device '{target_device}' ({eff_target}) "
            f"shares a parent disk or partition with install_disk '{install_disk}'"
        )

    if check_all_imported_pools:
        pools_map = _parse_zpool_devices_by_pool(
            zpool_status_text, realpath_fn=realpath_fn
        )
        for pool_name, pool_devs in pools_map.items():
            for pdev in pool_devs:
                pdev_lineage = _collect_lineage(pdev, nodes, children_by_parent)
                if target_lineage & pdev_lineage:
                    raise StateError(
                        f"Safety guard: target device '{target_device}' ({eff_target}) "
                        f"belongs to imported ZFS pool '{pool_name}' ({pdev})"
                    )
    else:
        rpool_devs = parse_rpool_devices(zpool_status_text, realpath_fn=realpath_fn)
        for rdev in rpool_devs:
            rdev_lineage = _collect_lineage(rdev, nodes, children_by_parent)
            if target_lineage & rdev_lineage:
                raise StateError(
                    f"Safety guard: target device '{target_device}' ({eff_target}) "
                    f"belongs to OS ZFS pool 'rpool' ({rdev})"
                )

    for rel_path in sorted(target_lineage):
        node = nodes.get(rel_path)
        if node is None:
            continue
        if node.mountpoints:
            raise StateError(
                f"Safety guard: target device '{target_device}' ({rel_path}) "
                f"has active mountpoint(s): {', '.join(node.mountpoints)}"
            )

    return eff_target, nodes, target_lineage


def check_safe_extra_disk(
    target_device: str,
    install_disk: str,
    lsblk_data: Mapping[str, object],
    *,
    rpool_status_text: str = "",
    blkid_output: str = "",
    resolved_target: str | None = None,
    resolved_install: str | None = None,
    realpath_fn: RealpathFn | None = None,
) -> str:
    """Verify ``target_device`` is safe to format for an extra storage pool.

    Aborts with ``StateError`` if ``target_device`` resolves to ``install_disk``,
    shares a disk/partition lineage with root/boot/``rpool``/``install_disk``,
    or already holds active mounts, filesystems, LVM PVs, or ZFS pools.
    Returns the resolved canonical device path.
    """
    eff_target, nodes, target_lineage = _check_extra_disk_protected(
        target_device,
        install_disk,
        lsblk_data,
        zpool_status_text=rpool_status_text,
        check_all_imported_pools=False,
        resolved_target=resolved_target,
        resolved_install=resolved_install,
        realpath_fn=realpath_fn,
    )

    for rel_path in sorted(target_lineage):
        node = nodes.get(rel_path)
        if node is not None and node.fstype is not None:
            raise StateError(
                f"Safety guard: target device '{target_device}' ({rel_path}) "
                f"already contains filesystem/pool '{node.fstype}'"
            )

    blkid_map = parse_blkid_devices(blkid_output)
    for bdev, bmeta in blkid_map.items():
        resolved_bdev = (
            _norm_dev(realpath_fn(bdev)) if realpath_fn is not None else bdev
        )
        if (
            bdev in target_lineage
            or resolved_bdev in target_lineage
            or _disk_stem(bdev) in target_lineage
            or _disk_stem(resolved_bdev) in target_lineage
        ):
            raise StateError(
                f"Safety guard: target device '{target_device}' ({bdev}) "
                f"has existing blkid signature: {bmeta}"
            )

    return eff_target


def check_wipeable_extra_disk(
    target_device: str,
    install_disk: str,
    lsblk_data: Mapping[str, object],
    *,
    zpool_status_text: str = "",
    resolved_target: str | None = None,
    resolved_install: str | None = None,
    realpath_fn: RealpathFn | None = None,
) -> str:
    """Verify ``target_device`` is safe to explicitly wipe for an extra storage pool.

    Unlike ``check_safe_extra_disk``, unmounted stale filesystems/partitions are
    permitted because wiping them is the explicit intent. Still strictly aborts
    if ``target_device`` matches or shares lineage with ``install_disk``, belongs
    to any currently imported ZFS pool (including ``rpool``), or has active mounts.
    """
    eff_target, _, _ = _check_extra_disk_protected(
        target_device,
        install_disk,
        lsblk_data,
        zpool_status_text=zpool_status_text,
        check_all_imported_pools=True,
        resolved_target=resolved_target,
        resolved_install=resolved_install,
        realpath_fn=realpath_fn,
    )
    return eff_target


async def _resolve_device_path(runner: SshRunner, device: str) -> str:
    res = await run_checked(
        runner,
        f"readlink -f {shlex.quote(device)}",
        error_context=f"Failed to resolve device path '{device}'",
    )
    resolved = res.stdout.strip()
    if not resolved.startswith("/dev/"):
        raise ExternalServiceError(
            f"Resolved path for '{device}' is not under /dev/: {resolved!r}"
        )
    return _norm_dev(resolved)


async def _build_realpath_map(
    runner: SshRunner,
    paths: set[str],
) -> dict[str, str]:
    resolved_map: dict[str, str] = {}
    for raw_path in sorted(paths):
        norm = _norm_dev(raw_path)
        if norm in resolved_map:
            continue
        res = await runner.run(f"readlink -f {shlex.quote(norm)}")
        candidate = res.stdout.strip()
        if res.exit_status == 0 and candidate.startswith("/dev/"):
            resolved_map[norm] = _norm_dev(candidate)
        else:
            resolved_map[norm] = norm
    return resolved_map


async def _pvesm_pool_exists(runner: SshRunner, pool_name: str) -> bool:
    res = await runner.run(f"pvesm status --storage {shlex.quote(pool_name)}")
    return res.exit_status == 0


async def _ensure_zfs_fast_pool(
    runner: SshRunner,
    pool: ExtraPoolDef,
    node_def: NodeDef,
    *,
    resolved_target: str,
    resolved_install: str,
    lsblk_data: Mapping[str, object],
    rpool_text: str,
    blkid_text: str,
    realpath_fn: RealpathFn,
) -> None:
    check_res = await runner.run("zpool list -H -o name fast")
    if check_res.exit_status == 0:
        status_res = await run_checked(
            runner,
            "zpool status -P fast",
            error_context="Failed to inspect existing ZFS pool 'fast'",
        )
        raw_existing_devs = parse_rpool_devices(status_res.stdout)
        extra_map = await _build_realpath_map(runner, raw_existing_devs)
        existing_devs = {extra_map.get(dev, dev) for dev in raw_existing_devs}
        nodes, children_by_parent = _flatten_lsblk(lsblk_data)
        target_lineage = _collect_lineage(resolved_target, nodes, children_by_parent)
        target_lineage.update(_collect_lineage(pool.device, nodes, children_by_parent))
        if existing_devs and not (existing_devs & target_lineage):
            raise StateError(
                f"Existing ZFS pool 'fast' uses {sorted(existing_devs)}, "
                f"expected '{pool.device}' ({resolved_target})"
            )
    else:
        safe_dev = check_safe_extra_disk(
            pool.device,
            node_def.install_disk,
            lsblk_data,
            rpool_status_text=rpool_text,
            blkid_output=blkid_text,
            resolved_target=resolved_target,
            resolved_install=resolved_install,
            realpath_fn=realpath_fn,
        )
        await run_checked(
            runner,
            f"zpool create -f -o ashift=12 fast {shlex.quote(safe_dev)}",
            error_context="Failed to create ZFS pool 'fast'",
        )
        await run_checked(
            runner,
            "zfs set compression=lz4 atime=off fast",
            error_context="Failed to configure ZFS pool 'fast' properties",
        )

    if not await _pvesm_pool_exists(runner, "fast"):
        await run_checked(
            runner,
            "pvesm add zfspool fast --pool fast --content images,rootdir --sparse 1",
            error_context="Failed to register ZFS pool 'fast' with pvesm",
        )


async def _ensure_lvmthin_hdd_pool(
    runner: SshRunner,
    pool: ExtraPoolDef,
    node_def: NodeDef,
    *,
    resolved_target: str,
    resolved_install: str,
    lsblk_data: Mapping[str, object],
    rpool_text: str,
    blkid_text: str,
    realpath_fn: RealpathFn,
) -> None:
    lvs_res = await runner.run("lvs --noheadings -o lv_name hdd/hdd")
    if lvs_res.exit_status == 0:
        pvs_res = await run_checked(
            runner,
            "pvs --noheadings -o pv_name -S vg_name=hdd",
            error_context="Failed to inspect existing LVM VG 'hdd'",
        )
        raw_pv_devs = {
            _norm_dev(line.strip())
            for line in pvs_res.stdout.splitlines()
            if line.strip()
        }
        pv_map = await _build_realpath_map(runner, raw_pv_devs)
        pv_devs = {pv_map.get(dev, dev) for dev in raw_pv_devs}
        nodes, children_by_parent = _flatten_lsblk(lsblk_data)
        target_lineage = _collect_lineage(resolved_target, nodes, children_by_parent)
        target_lineage.update(_collect_lineage(pool.device, nodes, children_by_parent))
        if pv_devs and not (pv_devs & target_lineage):
            raise StateError(
                f"Existing LVM VG 'hdd' uses {sorted(pv_devs)}, "
                f"expected '{pool.device}' ({resolved_target})"
            )
    else:
        safe_dev = check_safe_extra_disk(
            pool.device,
            node_def.install_disk,
            lsblk_data,
            rpool_status_text=rpool_text,
            blkid_output=blkid_text,
            resolved_target=resolved_target,
            resolved_install=resolved_install,
            realpath_fn=realpath_fn,
        )
        q_dev = shlex.quote(safe_dev)
        await run_checked(
            runner,
            f"pvcreate -ff -y {q_dev}",
            error_context="Failed to create LVM PV for 'hdd'",
        )
        await run_checked(
            runner,
            f"vgcreate hdd {q_dev}",
            error_context="Failed to create LVM VG 'hdd'",
        )
        vg_free_res = await run_checked(
            runner,
            "vgs --noheadings --nosuffix --units b -o vg_free hdd",
            error_context="Failed to query free space on LVM VG 'hdd'",
        )
        raw_vg_free = vg_free_res.stdout.strip()
        try:
            vg_free_bytes = int(raw_vg_free)
        except ValueError as exc:
            raise ExternalServiceError(
                f"Unexpected vgs vg_free output for 'hdd': {raw_vg_free!r}"
            ) from exc
        layout = compute_lvmthin_layout(vg_free_bytes)
        await run_checked(
            runner,
            (
                f"lvcreate --type thin-pool -L {layout.data_mib}M "
                f"--poolmetadatasize {layout.metadata_mib}M -n hdd hdd"
            ),
            error_context="Failed to create LVM thin-pool 'hdd/hdd'",
        )

    if not await _pvesm_pool_exists(runner, "hdd"):
        await run_checked(
            runner,
            "pvesm add lvmthin hdd --vgname hdd --thinpool hdd --content images,rootdir",
            error_context="Failed to register LVM-thin pool 'hdd' with pvesm",
        )


async def ensure_extra_pools(runner: SshRunner, node_def: NodeDef) -> None:
    """Idempotently enforce ``local-zfs`` sparse mode and provision ``fast`` / ``hdd`` pools."""
    if await _pvesm_pool_exists(runner, "local-zfs"):
        await run_checked(
            runner,
            "pvesm set local-zfs --sparse 1",
            error_context="Failed to enable sparse allocation on 'local-zfs'",
        )

    if not node_def.extra_pools:
        return

    lsblk_data = await _fetch_lsblk_json(runner)

    rpool_res = await runner.run("zpool status -P rpool")
    rpool_text = rpool_res.stdout if rpool_res.exit_status == 0 else ""

    blkid_res = await runner.run("blkid")
    blkid_text = blkid_res.stdout if blkid_res.exit_status == 0 else ""

    resolved_install = await _resolve_device_path(runner, node_def.install_disk)

    paths_to_resolve = parse_rpool_devices(rpool_text) | set(
        parse_blkid_devices(blkid_text)
    )
    realpath_map = await _build_realpath_map(runner, paths_to_resolve)
    realpath_map[_norm_dev(node_def.install_disk)] = resolved_install

    def _realpath(path: str) -> str:
        norm = _norm_dev(path)
        return realpath_map.get(norm, norm)

    for pool_name in ("fast", "hdd"):
        pool = node_def.extra_pools.get(pool_name)
        if pool is None:
            continue
        resolved_target = await _resolve_device_path(runner, pool.device)
        realpath_map[_norm_dev(pool.device)] = resolved_target

        if pool.kind == "zfs":
            await _ensure_zfs_fast_pool(
                runner,
                pool,
                node_def,
                resolved_target=resolved_target,
                resolved_install=resolved_install,
                lsblk_data=lsblk_data,
                rpool_text=rpool_text,
                blkid_text=blkid_text,
                realpath_fn=_realpath,
            )
        else:
            await _ensure_lvmthin_hdd_pool(
                runner,
                pool,
                node_def,
                resolved_target=resolved_target,
                resolved_install=resolved_install,
                lsblk_data=lsblk_data,
                rpool_text=rpool_text,
                blkid_text=blkid_text,
                realpath_fn=_realpath,
            )


async def _fetch_lsblk_json(runner: SshRunner) -> Mapping[str, object]:
    lsblk_res = await run_checked(
        runner,
        "lsblk -J -b -o NAME,KNAME,PKNAME,PATH,TYPE,MOUNTPOINT,MOUNTPOINTS,FSTYPE",
        error_context="Failed to inspect block devices via lsblk",
    )
    try:
        parsed_lsblk = cast(object, json.loads(lsblk_res.stdout))
    except ValueError as exc:
        raise ExternalServiceError(f"Invalid lsblk JSON output: {exc}") from exc
    if not isinstance(parsed_lsblk, Mapping):
        raise ExternalServiceError("lsblk JSON output is not an object")
    return cast(Mapping[str, object], parsed_lsblk)


async def wipe_extra_pool_disk(
    runner: SshRunner,
    node_def: NodeDef,
    pool_name: ExtraPoolName,
) -> str:
    """Safely wipe stale signatures/partitions on an extra-pool disk via SSH."""
    pool = node_def.extra_pools.get(pool_name)
    if pool is None:
        raise StateError(
            f"Node '{node_def.name}' does not define extra pool '{pool_name}'"
        )
    if await _pvesm_pool_exists(runner, pool_name):
        raise StateError(
            f"Safety guard: Proxmox storage '{pool_name}' is already registered in pvesm"
        )

    lsblk_data = await _fetch_lsblk_json(runner)
    zpool_res = await runner.run("zpool status -P")
    zpool_text = zpool_res.stdout if zpool_res.exit_status == 0 else ""

    resolved_install = await _resolve_device_path(runner, node_def.install_disk)
    resolved_target = await _resolve_device_path(runner, pool.device)

    all_zpool_devs: set[str] = set()
    for devs in _parse_zpool_devices_by_pool(zpool_text).values():
        all_zpool_devs.update(devs)
    realpath_map = await _build_realpath_map(runner, all_zpool_devs)
    realpath_map[_norm_dev(node_def.install_disk)] = resolved_install
    realpath_map[_norm_dev(pool.device)] = resolved_target

    def _realpath(path: str) -> str:
        norm = _norm_dev(path)
        return realpath_map.get(norm, norm)

    safe_dev = check_wipeable_extra_disk(
        pool.device,
        node_def.install_disk,
        lsblk_data,
        zpool_status_text=zpool_text,
        resolved_target=resolved_target,
        resolved_install=resolved_install,
        realpath_fn=_realpath,
    )

    # Wipe child partition signatures first, then the disk itself and its GPT/MBR tables.
    nodes, children_by_parent = _flatten_lsblk(lsblk_data)
    descendants = [
        path
        for path in sorted(_collect_lineage(safe_dev, nodes, children_by_parent))
        if path != safe_dev and path in nodes and nodes[path].dev_type == "part"
    ]
    for part_path in descendants:
        await run_checked(
            runner,
            f"wipefs -a {shlex.quote(part_path)}",
            error_context=f"Failed to wipe partition signatures on '{part_path}'",
        )

    q_dev = shlex.quote(safe_dev)
    await run_checked(
        runner,
        f"wipefs -a {q_dev}",
        error_context=f"Failed to wipe filesystem signatures on '{safe_dev}'",
    )
    await run_checked(
        runner,
        f"if command -v sgdisk >/dev/null 2>&1; then sgdisk --zap-all {q_dev}; fi",
        error_context=f"Failed to zap partition table on '{safe_dev}'",
    )
    await runner.run(
        f"partprobe {q_dev} >/dev/null 2>&1 || true; udevadm settle >/dev/null 2>&1 || true"
    )

    # Re-verify that the disk now passes the strict onboard cleanliness check.
    post_lsblk = await _fetch_lsblk_json(runner)
    rpool_res = await runner.run("zpool status -P rpool")
    rpool_text = rpool_res.stdout if rpool_res.exit_status == 0 else ""
    blkid_res = await runner.run("blkid")
    blkid_text = blkid_res.stdout if blkid_res.exit_status == 0 else ""
    post_paths = parse_rpool_devices(rpool_text) | set(parse_blkid_devices(blkid_text))
    post_map = await _build_realpath_map(runner, post_paths)
    post_map[_norm_dev(node_def.install_disk)] = resolved_install
    post_map[_norm_dev(pool.device)] = safe_dev

    check_safe_extra_disk(
        pool.device,
        node_def.install_disk,
        post_lsblk,
        rpool_status_text=rpool_text,
        blkid_output=blkid_text,
        resolved_target=safe_dev,
        resolved_install=resolved_install,
        realpath_fn=lambda p: post_map.get(_norm_dev(p), _norm_dev(p)),
    )
    return safe_dev
