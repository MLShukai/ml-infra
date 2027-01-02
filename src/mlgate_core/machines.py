"""Pure stdlib ``machines.yaml`` data models, parser, and JSON helpers."""

import ipaddress
import json
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, cast

from mlgate_core.errors import ValidationError

type GpuVendor = Literal["nvidia", "amd"]
type ExtraPoolName = Literal["fast", "hdd"]
type ExtraPoolKind = Literal["zfs", "lvmthin"]

_NODE_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_GPU_TYPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_FLAVOR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_DEVICE_PATH_RE = re.compile(r"^/dev/[A-Za-z0-9._:+/-]+$")
_MAC_HEX_RE = re.compile(r"^[0-9a-fA-F]{12}$")
_PCI_ADDR_FULL_RE = re.compile(
    r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$"
)
_PCI_ADDR_SHORT_RE = re.compile(r"^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$")


def normalize_pci_address(raw: str, *, field_name: str = "pci") -> str:
    """Validate and normalize a PCI BDF address to lowercase ``0000:bb:dd.f``."""
    cleaned = raw.strip()
    if _PCI_ADDR_FULL_RE.match(cleaned):
        return cleaned.lower()
    if _PCI_ADDR_SHORT_RE.match(cleaned):
        return f"0000:{cleaned.lower()}"
    raise ValidationError(
        f"{field_name} '{raw}' は PCI アドレス形式（例: 0000:01:00.0）である必要があります"
    )


def normalize_mac(raw: str) -> str:
    """Validate and normalize a MAC address to lowercase ``aa:bb:cc:dd:ee:ff``."""
    cleaned = raw.strip()
    if ":" in cleaned:
        parts = cleaned.split(":")
        if len(parts) != 6 or any(len(p) != 2 for p in parts):
            raise ValidationError(f"MAC アドレスの形式が不正です: '{raw}'")
        joined = "".join(parts)
    elif "-" in cleaned:
        parts = cleaned.split("-")
        if len(parts) != 6 or any(len(p) != 2 for p in parts):
            raise ValidationError(f"MAC アドレスの形式が不正です: '{raw}'")
        joined = "".join(parts)
    else:
        raise ValidationError(f"MAC アドレスの形式が不正です: '{raw}'")

    if not _MAC_HEX_RE.match(joined):
        raise ValidationError(f"MAC アドレスの形式が不正です: '{raw}'")
    lowered = joined.lower()
    return ":".join(lowered[i : i + 2] for i in range(0, 12, 2))


def normalize_device_path(device: str, *, field_name: str = "device") -> str:
    """Validate and normalize a Linux block device path under ``/dev/``."""
    cleaned = device.strip()
    if ".." in cleaned.split("/"):
        raise ValidationError(f"{field_name} '{cleaned}' に '..' は使用できません")
    if (
        not cleaned.startswith("/dev/")
        or len(cleaned) <= 5
        or not _DEVICE_PATH_RE.match(cleaned)
    ):
        raise ValidationError(
            f"{field_name} '{cleaned}' は '/dev/...' 形式の安全なパスである必要があります"
        )
    normalized = posixpath.normpath(cleaned)
    if (
        not normalized.startswith("/dev/")
        or len(normalized) <= 5
        or not _DEVICE_PATH_RE.match(normalized)
    ):
        raise ValidationError(
            f"{field_name} '{cleaned}' は '/dev/...' 形式の安全なパスである必要があります"
        )
    return normalized


@dataclass(frozen=True, slots=True)
class GpuTypeDef:
    """GPU hardware model definition from ``machines.yaml``."""

    name: str
    vendor: GpuVendor
    vram_gb: int
    power_limit_watts: int | None = None
    gpu_unlock: bool = False


@dataclass(frozen=True, slots=True)
class ExtraPoolDef:
    """Optional secondary local storage pool on a Proxmox node."""

    name: ExtraPoolName
    device: str
    kind: ExtraPoolKind
    vm_quota_gb: int


@dataclass(frozen=True, slots=True)
class NodeDef:
    """Declarative standalone Proxmox VE node entry."""

    name: str
    ip: str
    mac: str
    install_disk: str
    gpus: dict[str, int]
    extra_pools: dict[ExtraPoolName, ExtraPoolDef] = field(
        default_factory=dict[ExtraPoolName, ExtraPoolDef]
    )
    allow_flavors: tuple[str, ...] = ()
    pci_devices: tuple[str, ...] = ()
    power_limit_watts: dict[str, int] = field(default_factory=dict[str, int])
    desktop_display_pci: str | None = None
    cpu_label: str | None = None
    retire: bool = False


@dataclass(frozen=True, slots=True)
class FlavorDef:
    """Requestable GPU VM resource profile."""

    name: str
    gpus: dict[str, int]
    vcpus: int
    ram_gb: int
    disk_gb: int


class _HasPowerLimitWatts(Protocol):
    @property
    def power_limit_watts(self) -> Mapping[str, int]: ...


class _HasGpus(Protocol):
    @property
    def gpus(self) -> Mapping[str, int]: ...


def node_wants_gpu_unlock(
    node: _HasGpus,
    gpu_types: Mapping[str, GpuTypeDef],
) -> bool:
    """Return ``True`` if any mounted GPU type on ``node`` opts into host ``gpu_unlock``."""
    for gpu_type, count in node.gpus.items():
        if count <= 0:
            continue
        gdef = gpu_types.get(gpu_type)
        if gdef is not None and gdef.gpu_unlock:
            return True
    return False


def resolve_gpu_power_limits(
    node: _HasPowerLimitWatts,
    gpu_types: Mapping[str, GpuTypeDef],
    flavor: FlavorDef,
) -> dict[str, int]:
    """Resolve effective ``{gpu_type: watts}`` power limits (node override > gpu_type default)."""
    limits: dict[str, int] = {}
    for gpu_type in flavor.gpus:
        if gpu_type in node.power_limit_watts:
            limits[gpu_type] = node.power_limit_watts[gpu_type]
            continue
        gdef = gpu_types.get(gpu_type)
        if gdef is not None and gdef.power_limit_watts is not None:
            limits[gpu_type] = gdef.power_limit_watts
    return limits


def resolve_effective_flavor(
    base: FlavorDef,
    *,
    vcpus: int | None = None,
    ram_gb: int | None = None,
) -> FlavorDef:
    """Return ``base`` with optional custom ``vcpus`` / ``ram_gb`` overrides applied."""
    eff_vcpus = base.vcpus if vcpus is None else vcpus
    eff_ram_gb = base.ram_gb if ram_gb is None else ram_gb
    if eff_vcpus == base.vcpus and eff_ram_gb == base.ram_gb:
        return base
    return FlavorDef(
        name=base.name,
        gpus=dict(base.gpus),
        vcpus=eff_vcpus,
        ram_gb=eff_ram_gb,
        disk_gb=base.disk_gb,
    )


def flavor_total_vram_gb(
    flavor: FlavorDef,
    gpu_types: Mapping[str, GpuTypeDef],
) -> int | None:
    """Return total VRAM in GiB for ``flavor``, or ``None`` if empty or unknown GPU type."""
    if not flavor.gpus:
        return None
    total = 0
    for gpu_type, count in flavor.gpus.items():
        gdef = gpu_types.get(gpu_type)
        if gdef is None or count <= 0:
            return None
        total += gdef.vram_gb * count
    return total


@dataclass(frozen=True, slots=True)
class MachinesConfig:
    """Validated ``machines.yaml`` cluster configuration."""

    gpu_types: dict[str, GpuTypeDef]
    nodes: dict[str, NodeDef]
    flavors: dict[str, FlavorDef]

    def to_dict(self) -> dict[str, object]:
        """Serialize into a JSON-compatible dictionary."""
        return {
            "gpu_types": {
                name: {
                    "vendor": g.vendor,
                    "vram_gb": g.vram_gb,
                    **(
                        {"power_limit_watts": g.power_limit_watts}
                        if g.power_limit_watts is not None
                        else {}
                    ),
                    **({"gpu_unlock": True} if g.gpu_unlock else {}),
                }
                for name, g in self.gpu_types.items()
            },
            "nodes": {
                name: {
                    "ip": n.ip,
                    "mac": n.mac,
                    "install_disk": n.install_disk,
                    "gpus": dict(n.gpus),
                    "extra_pools": {
                        pname: {
                            "device": p.device,
                            "kind": p.kind,
                            "vm_quota_gb": p.vm_quota_gb,
                        }
                        for pname, p in n.extra_pools.items()
                    },
                    "allow_flavors": list(n.allow_flavors),
                    "pci_devices": list(n.pci_devices),
                    "power_limit_watts": dict(n.power_limit_watts),
                    **(
                        {"desktop_display_pci": n.desktop_display_pci}
                        if n.desktop_display_pci is not None
                        else {}
                    ),
                    **({"cpu_label": n.cpu_label} if n.cpu_label is not None else {}),
                    "retire": n.retire,
                }
                for name, n in self.nodes.items()
            },
            "flavors": {
                name: {
                    "gpus": dict(f.gpus),
                    "vcpus": f.vcpus,
                    "ram_gb": f.ram_gb,
                    "disk_gb": f.disk_gb,
                }
                for name, f in self.flavors.items()
            },
        }

    def to_json(self) -> str:
        """Serialize into canonical JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw_json: str) -> "MachinesConfig":
        """Deserialize and validate from JSON string."""
        loaded = cast(object, json.loads(raw_json))
        if not isinstance(loaded, Mapping):
            raise ValidationError("machines_config_json の形式が不正です")
        return parse_machines_data(cast(Mapping[str, object], loaded))


def _require_mapping(val: object, context: str) -> Mapping[str, object]:
    if not isinstance(val, Mapping):
        raise ValidationError(f"{context} はマッピングである必要があります")
    return cast(Mapping[str, object], val)


def _require_str(val: object, context: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"{context} は空でない文字列である必要があります")
    return val.strip()


def _require_int(val: object, context: str, *, minimum: int = 1) -> int:
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValidationError(f"{context} は整数である必要があります")
    if val < minimum:
        raise ValidationError(f"{context} は {minimum} 以上である必要があります")
    return val


def _require_bool(val: object, context: str) -> bool:
    if not isinstance(val, bool):
        raise ValidationError(f"{context} は真偽値である必要があります")
    return val


def _parse_gpu_map(
    raw: object,
    gpu_types: Mapping[str, GpuTypeDef],
    context: str,
    *,
    allow_empty: bool = False,
) -> dict[str, int]:
    if allow_empty and raw is None:
        return {}
    mapping = _require_mapping(raw, context)
    if not mapping and not allow_empty:
        raise ValidationError(f"{context} は 1 つ以上の GPU を指定する必要があります")
    parsed: dict[str, int] = {}
    for raw_gt, raw_count in mapping.items():
        gt = _require_str(raw_gt, f"{context} の GPU 種別名")
        if gt not in gpu_types:
            raise ValidationError(f"{context}: 未定義の GPU 種別 '{gt}' です")
        parsed[gt] = _require_int(raw_count, f"{context}.{gt}", minimum=1)
    return parsed


def parse_machines_data(raw: Mapping[str, object]) -> MachinesConfig:
    """Parse and validate decoded ``machines.yaml`` mapping (pure stdlib)."""
    root = _require_mapping(raw, "machines.yaml")

    raw_gpu_types = _require_mapping(root.get("gpu_types", {}), "gpu_types")
    gpu_types: dict[str, GpuTypeDef] = {}
    for raw_name, raw_spec in raw_gpu_types.items():
        name = _require_str(raw_name, "gpu_types キー")
        if not _GPU_TYPE_NAME_RE.match(name):
            raise ValidationError(f"GPU 種別名 '{name}' の形式が不正です")
        spec = _require_mapping(raw_spec, f"gpu_types.{name}")
        vendor_str = _require_str(spec.get("vendor"), f"gpu_types.{name}.vendor")
        if vendor_str not in {"nvidia", "amd"}:
            raise ValidationError(
                f"gpu_types.{name}.vendor '{vendor_str}' は 'nvidia' または 'amd' である必要があります"
            )
        vendor = cast(GpuVendor, vendor_str)
        vram_gb = _require_int(
            spec.get("vram_gb"), f"gpu_types.{name}.vram_gb", minimum=1
        )
        power_limit_watts: int | None = None
        if "power_limit_watts" in spec and spec["power_limit_watts"] is not None:
            power_limit_watts = _require_int(
                spec["power_limit_watts"],
                f"gpu_types.{name}.power_limit_watts",
                minimum=1,
            )
        gpu_unlock = False
        if "gpu_unlock" in spec and spec["gpu_unlock"] is not None:
            gpu_unlock = _require_bool(
                spec["gpu_unlock"], f"gpu_types.{name}.gpu_unlock"
            )
        if gpu_unlock and vendor != "nvidia":
            raise ValidationError(
                f"gpu_types.{name}.gpu_unlock は vendor='nvidia' のみ有効化できます"
            )
        gpu_types[name] = GpuTypeDef(
            name=name,
            vendor=vendor,
            vram_gb=vram_gb,
            power_limit_watts=power_limit_watts,
            gpu_unlock=gpu_unlock,
        )

    raw_flavors = _require_mapping(root.get("flavors", {}), "flavors")
    flavors: dict[str, FlavorDef] = {}
    for raw_name, raw_spec in raw_flavors.items():
        name = _require_str(raw_name, "flavors キー")
        if not _FLAVOR_NAME_RE.match(name):
            raise ValidationError(f"Flavor 名 '{name}' の形式が不正です")
        spec = _require_mapping(raw_spec, f"flavors.{name}")
        gpus = _parse_gpu_map(
            spec.get("gpus"),
            gpu_types,
            f"flavors.{name}.gpus",
            allow_empty=True,
        )
        vcpus = _require_int(spec.get("vcpus"), f"flavors.{name}.vcpus", minimum=1)
        ram_gb = _require_int(spec.get("ram_gb"), f"flavors.{name}.ram_gb", minimum=1)
        disk_gb = _require_int(
            spec.get("disk_gb"), f"flavors.{name}.disk_gb", minimum=10
        )
        flavors[name] = FlavorDef(
            name=name,
            gpus=gpus,
            vcpus=vcpus,
            ram_gb=ram_gb,
            disk_gb=disk_gb,
        )

    raw_nodes = _require_mapping(root.get("nodes", {}), "nodes")
    nodes: dict[str, NodeDef] = {}
    seen_ips: set[str] = set()
    seen_macs: set[str] = set()

    for raw_name, raw_spec in raw_nodes.items():
        name = _require_str(raw_name, "nodes キー")
        if not _NODE_NAME_RE.match(name):
            raise ValidationError(f"ノード名 '{name}' の形式が不正です")
        spec = _require_mapping(raw_spec, f"nodes.{name}")

        ip_raw = _require_str(spec.get("ip"), f"nodes.{name}.ip")
        try:
            ip = str(ipaddress.IPv4Address(ip_raw))
        except ipaddress.AddressValueError as exc:
            raise ValidationError(f"nodes.{name}.ip '{ip_raw}' が不正です") from exc
        if ip in seen_ips:
            raise ValidationError(f"IP アドレス '{ip}' が複数ノードで重複しています")
        seen_ips.add(ip)

        mac_raw = _require_str(spec.get("mac"), f"nodes.{name}.mac")
        mac = normalize_mac(mac_raw)
        if mac in seen_macs:
            raise ValidationError(f"MAC アドレス '{mac}' が複数ノードで重複しています")
        seen_macs.add(mac)

        install_disk_raw = _require_str(
            spec.get("install_disk"), f"nodes.{name}.install_disk"
        )
        install_disk = normalize_device_path(
            install_disk_raw, field_name=f"nodes.{name}.install_disk"
        )

        gpus = _parse_gpu_map(spec.get("gpus"), gpu_types, f"nodes.{name}.gpus")

        extra_pools: dict[ExtraPoolName, ExtraPoolDef] = {}
        seen_devices: set[str] = {install_disk}
        if "extra_pools" in spec and spec["extra_pools"] is not None:
            raw_pools = _require_mapping(
                spec["extra_pools"], f"nodes.{name}.extra_pools"
            )
            for raw_pool_name, raw_pool_spec in raw_pools.items():
                pool_name_str = _require_str(
                    raw_pool_name, f"nodes.{name}.extra_pools キー"
                )
                if pool_name_str not in {"fast", "hdd"}:
                    raise ValidationError(
                        f"nodes.{name}.extra_pools.{pool_name_str}: プール名は 'fast' または 'hdd' のみ許可されます"
                    )
                pool_name = cast(ExtraPoolName, pool_name_str)
                pool_map = _require_mapping(
                    raw_pool_spec, f"nodes.{name}.extra_pools.{pool_name}"
                )
                dev_raw = _require_str(
                    pool_map.get("device"),
                    f"nodes.{name}.extra_pools.{pool_name}.device",
                )
                device = normalize_device_path(
                    dev_raw,
                    field_name=f"nodes.{name}.extra_pools.{pool_name}.device",
                )
                if device in seen_devices:
                    raise ValidationError(
                        f"nodes.{name}.extra_pools.{pool_name}.device '{device}' が "
                        "install_disk または他のプールと重複しています"
                    )
                seen_devices.add(device)

                kind_str = _require_str(
                    pool_map.get("kind"),
                    f"nodes.{name}.extra_pools.{pool_name}.kind",
                )
                if pool_name == "fast" and kind_str != "zfs":
                    raise ValidationError(
                        f"nodes.{name}.extra_pools.fast.kind は 'zfs' である必要があります"
                    )
                if pool_name == "hdd" and kind_str != "lvmthin":
                    raise ValidationError(
                        f"nodes.{name}.extra_pools.hdd.kind は 'lvmthin' である必要があります"
                    )
                kind = cast(ExtraPoolKind, kind_str)
                vm_quota_gb = _require_int(
                    pool_map.get("vm_quota_gb"),
                    f"nodes.{name}.extra_pools.{pool_name}.vm_quota_gb",
                    minimum=1,
                )
                extra_pools[pool_name] = ExtraPoolDef(
                    name=pool_name,
                    device=device,
                    kind=kind,
                    vm_quota_gb=vm_quota_gb,
                )

        allow_flavors_list: list[str] = []
        if "allow_flavors" in spec and spec["allow_flavors"] is not None:
            raw_af = spec["allow_flavors"]
            if not isinstance(raw_af, list | tuple):
                raise ValidationError(
                    f"nodes.{name}.allow_flavors はリストである必要があります"
                )
            for item in cast(list[object] | tuple[object, ...], raw_af):
                fname = _require_str(item, f"nodes.{name}.allow_flavors 要素")
                if fname not in flavors:
                    raise ValidationError(
                        f"nodes.{name}.allow_flavors: 未定義の Flavor '{fname}' です"
                    )
                if fname not in allow_flavors_list:
                    allow_flavors_list.append(fname)

        pci_devices_list: list[str] = []
        if "pci_devices" in spec and spec["pci_devices"] is not None:
            raw_pci = spec["pci_devices"]
            if not isinstance(raw_pci, list | tuple):
                raise ValidationError(
                    f"nodes.{name}.pci_devices はリストである必要があります"
                )
            for item in cast(list[object] | tuple[object, ...], raw_pci):
                pci = _require_str(item, f"nodes.{name}.pci_devices 要素")
                if pci not in pci_devices_list:
                    pci_devices_list.append(pci)

        power_limit_watts_map: dict[str, int] = {}
        if "power_limit_watts" in spec and spec["power_limit_watts"] is not None:
            raw_pl = _require_mapping(
                spec["power_limit_watts"], f"nodes.{name}.power_limit_watts"
            )
            for raw_gt, raw_watts in raw_pl.items():
                gt = _require_str(raw_gt, f"nodes.{name}.power_limit_watts キー")
                if gt not in gpu_types:
                    raise ValidationError(
                        f"nodes.{name}.power_limit_watts: 未定義の GPU 種別 '{gt}' です"
                    )
                if gt not in gpus:
                    raise ValidationError(
                        f"nodes.{name}.power_limit_watts: ノードに搭載されていない GPU 種別 '{gt}' です"
                    )
                power_limit_watts_map[gt] = _require_int(
                    raw_watts,
                    f"nodes.{name}.power_limit_watts.{gt}",
                    minimum=1,
                )

        desktop_display_pci: str | None = None
        if "desktop_display_pci" in spec and spec["desktop_display_pci"] is not None:
            raw_display_pci = _require_str(
                spec["desktop_display_pci"], f"nodes.{name}.desktop_display_pci"
            )
            desktop_display_pci = normalize_pci_address(
                raw_display_pci, field_name=f"nodes.{name}.desktop_display_pci"
            )

        cpu_label: str | None = None
        if "cpu_label" in spec and spec["cpu_label"] is not None:
            cpu_label = _require_str(spec["cpu_label"], f"nodes.{name}.cpu_label")
            if "\n" in cpu_label or "\r" in cpu_label:
                raise ValidationError(
                    f"nodes.{name}.cpu_label に改行文字は使用できません"
                )
            if len(cpu_label) > 64:
                raise ValidationError(
                    f"nodes.{name}.cpu_label は 64 文字以内である必要があります"
                )

        retire = False
        if "retire" in spec and spec["retire"] is not None:
            retire = _require_bool(spec["retire"], f"nodes.{name}.retire")

        nodes[name] = NodeDef(
            name=name,
            ip=ip,
            mac=mac,
            install_disk=install_disk,
            gpus=gpus,
            extra_pools=extra_pools,
            allow_flavors=tuple(allow_flavors_list),
            pci_devices=tuple(pci_devices_list),
            power_limit_watts=power_limit_watts_map,
            desktop_display_pci=desktop_display_pci,
            cpu_label=cpu_label,
            retire=retire,
        )

    return MachinesConfig(gpu_types=gpu_types, nodes=nodes, flavors=flavors)
