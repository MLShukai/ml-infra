"""YAML parsers and validators for ``machines.yaml``, ``packages/base.yaml``, and ``alerts/``."""

import ipaddress
import re
from pathlib import Path
from typing import Literal, cast

import yaml

from mlgate_core.errors import ValidationError
from mlgate_core.types import (
    AlertRuleFile,
    BasePackages,
    MachineDef,
    StorageConfigDef,
    StorageHomeDef,
    StorageVolumeDef,
)
from mlgate_core.validation import (
    validate_package_name,
    validate_storage_config,
    validate_storage_volume_name,
    validate_tag_name,
)

_MACHINE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VALID_OS: frozenset[str] = frozenset({"debian", "ubuntu", "arch", "fedora"})
_VALID_GPU: frozenset[str] = frozenset({"nvidia", "amd", "none"})
_VALID_DISPLAY: frozenset[str] = frozenset({"nvidia", "igpu"})
_VALID_STATE: frozenset[str] = frozenset({"active", "retire"})


def _as_mapping(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValidationError(f"{context} は YAML マッピングである必要があります")
    raw_dict = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for k, v in raw_dict.items():
        if not isinstance(k, str):
            raise ValidationError(
                f"{context} のキーは文字列である必要があります: {k!r}"
            )
        result[k] = v
    return result


def _as_str_list(value: object, context: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f"{context} はリストである必要があります")
    raw_list = cast(list[object], value)
    items: list[str] = []
    for item in raw_list:
        if not isinstance(item, str):
            raise ValidationError(
                f"{context} の要素は文字列である必要があります: {item!r}"
            )
        items.append(item)
    return items


def _require_str(mapping: dict[str, object], key: str, context: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"{context}.{key} は空でない文字列である必要があります")
    return val.strip()


def _require_non_bool_int(mapping: dict[str, object], key: str, context: str) -> int:
    val = mapping.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValidationError(f"{context}.{key} は整数である必要があります")
    return val


def _require_bool(mapping: dict[str, object], key: str, context: str) -> bool:
    val = mapping.get(key)
    if not isinstance(val, bool):
        raise ValidationError(f"{context}.{key} は真偽値である必要があります")
    return val


def _optional_str(
    mapping: dict[str, object], key: str, default: str, context: str
) -> str:
    if key not in mapping:
        return default
    return _require_str(mapping, key, context)


def _reject_unknown_keys(
    mapping: dict[str, object], allowed: frozenset[str], context: str
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ValidationError(
            f"{context} に未知のキーが含まれています: {', '.join(unknown)}"
        )


def _parse_storage_config(raw_storage: object, context: str) -> StorageConfigDef | None:
    if raw_storage is None:
        return None
    storage_map = _as_mapping(raw_storage, context)
    _reject_unknown_keys(storage_map, frozenset({"home", "volumes"}), context)

    home_def: StorageHomeDef | None = None
    raw_home = storage_map.get("home")
    if raw_home is not None:
        home_ctx = f"{context}.home"
        home_map = _as_mapping(raw_home, home_ctx)
        _reject_unknown_keys(home_map, frozenset({"device", "fstype"}), home_ctx)
        home_def = StorageHomeDef(
            device=_require_str(home_map, "device", home_ctx),
            fstype=_optional_str(home_map, "fstype", "ext4", home_ctx),
        )

    volumes_list: list[StorageVolumeDef] = []
    raw_volumes = storage_map.get("volumes")
    if raw_volumes is not None:
        if not isinstance(raw_volumes, list):
            raise ValidationError(f"{context}.volumes はリストである必要があります")
        raw_vol_items = cast(list[object], raw_volumes)
        for v_idx, raw_vol in enumerate(raw_vol_items):
            vol_ctx = f"{context}.volumes[{v_idx}]"
            vol_map = _as_mapping(raw_vol, vol_ctx)
            _reject_unknown_keys(
                vol_map,
                frozenset({"name", "device", "mountpoint", "fstype"}),
                vol_ctx,
            )
            vol_name = validate_storage_volume_name(
                _require_str(vol_map, "name", vol_ctx)
            )
            volumes_list.append(
                StorageVolumeDef(
                    name=vol_name,
                    device=_require_str(vol_map, "device", vol_ctx),
                    mountpoint=_optional_str(
                        vol_map, "mountpoint", f"/mnt/{vol_name}", vol_ctx
                    ),
                    fstype=_optional_str(vol_map, "fstype", "ext4", vol_ctx),
                )
            )

    if home_def is None and not volumes_list:
        return None

    return validate_storage_config(
        StorageConfigDef(home=home_def, volumes=tuple(volumes_list))
    )


class YamlConfigParser:
    """Validates and parses declarative repository YAML definitions."""

    def parse_machines_text(self, raw_yaml: str) -> tuple[MachineDef, ...]:
        """Parse and validate ``machines.yaml`` text into ordered ``MachineDef`` items."""
        try:
            loaded = cast(object, yaml.safe_load(raw_yaml))
        except yaml.YAMLError as exc:
            raise ValidationError(
                f"machines.yaml の YAML 構文が不正です: {exc}"
            ) from exc

        root = _as_mapping(loaded, "machines.yaml")
        if "machines" not in root:
            raise ValidationError(
                "machines.yaml にはトップレベル 'machines' キーが必要です"
            )
        machines_map = _as_mapping(root["machines"], "machines.yaml.machines")

        machine_names = frozenset(machines_map.keys())
        parsed: list[MachineDef] = []

        for idx, (name, raw_entry) in enumerate(machines_map.items()):
            if not _MACHINE_NAME_RE.match(name) or name == "all":
                raise ValidationError(f"マシン名 '{name}' の形式が不正です")
            ctx = f"machines.{name}"
            entry = _as_mapping(raw_entry, ctx)

            raw_ip = _require_str(entry, "ip", ctx)
            try:
                ip_addr = str(ipaddress.ip_address(raw_ip))
            except ValueError as exc:
                raise ValidationError(
                    f"{ctx}.ip '{raw_ip}' は有効な IP アドレスではありません"
                ) from exc

            os_name = _require_str(entry, "os", ctx)
            if os_name not in _VALID_OS:
                raise ValidationError(
                    f"{ctx}.os '{os_name}' は未対応です（許可: {', '.join(sorted(_VALID_OS))}）"
                )

            gpu_kind = _require_str(entry, "gpu", ctx)
            if gpu_kind not in _VALID_GPU:
                raise ValidationError(
                    f"{ctx}.gpu '{gpu_kind}' が不正です（許可: {', '.join(sorted(_VALID_GPU))}）"
                )

            gpus = _require_non_bool_int(entry, "gpus", ctx)
            if gpus < 0:
                raise ValidationError(f"{ctx}.gpus は 0 以上である必要があります")

            shared = _require_bool(entry, "shared", ctx)

            raw_tags = _as_str_list(entry.get("tags"), f"{ctx}.tags")
            validated_tags = tuple(
                validate_tag_name(tag, machine_names=machine_names) for tag in raw_tags
            )

            display_raw = entry.get("display", "nvidia")
            if not isinstance(display_raw, str) or display_raw not in _VALID_DISPLAY:
                raise ValidationError(
                    f"{ctx}.display '{display_raw!r}' が不正です（許可: nvidia, igpu）"
                )

            state_raw = entry.get("state", "active")
            if not isinstance(state_raw, str) or state_raw not in _VALID_STATE:
                raise ValidationError(
                    f"{ctx}.state '{state_raw!r}' が不正です（許可: active, retire）"
                )
            state_val = cast(Literal["active", "retire"], state_raw)

            sort_raw = entry.get("sort_order", idx)
            if not isinstance(sort_raw, int) or isinstance(sort_raw, bool):
                raise ValidationError(f"{ctx}.sort_order は整数である必要があります")

            branch_raw = entry.get("nvidia_driver_branch")
            branch_val: str | None = None
            if branch_raw is not None:
                if isinstance(branch_raw, bool) or not isinstance(
                    branch_raw, (str, int)
                ):
                    raise ValidationError(
                        f"{ctx}.nvidia_driver_branch は文字列または整数である必要があります"
                    )
                branch_str = str(branch_raw).strip()
                if not branch_str:
                    raise ValidationError(
                        f"{ctx}.nvidia_driver_branch は空にできません"
                    )
                branch_val = branch_str

            storage_def = _parse_storage_config(entry.get("storage"), f"{ctx}.storage")

            parsed.append(
                MachineDef(
                    name=name,
                    ip=ip_addr,
                    os=os_name,
                    gpu=gpu_kind,
                    gpus=gpus,
                    shared=shared,
                    manual_tags=validated_tags,
                    display=display_raw,
                    sort_order=sort_raw,
                    state=state_val,
                    nvidia_driver_branch=branch_val,
                    storage=storage_def,
                )
            )

        return tuple(parsed)

    def parse_machines_file(self, path: Path) -> tuple[MachineDef, ...]:
        """Read and validate ``machines.yaml`` from disk."""
        if not path.is_file():
            raise ValidationError(f"machines.yaml が見つかりません: {path}")
        return self.parse_machines_text(path.read_text(encoding="utf-8"))

    def parse_base_packages_text(self, raw_yaml: str) -> BasePackages:
        """Parse and validate ``packages/base.yaml`` text."""
        try:
            loaded = cast(object, yaml.safe_load(raw_yaml))
        except yaml.YAMLError as exc:
            raise ValidationError(f"base.yaml の YAML 構文が不正です: {exc}") from exc

        root = _as_mapping(loaded, "base.yaml")
        if "all" not in root:
            raise ValidationError("base.yaml には 'all' キーが必要です")

        all_pkgs = tuple(
            validate_package_name(pkg)
            for pkg in _as_str_list(root.get("all"), "base.yaml.all")
        )

        tags_map: dict[str, tuple[str, ...]] = {}
        raw_tags = root.get("tags")
        if raw_tags is not None:
            tags_dict = _as_mapping(raw_tags, "base.yaml.tags")
            for tag_name, pkg_list in tags_dict.items():
                clean_tag = validate_tag_name(tag_name)
                tags_map[clean_tag] = tuple(
                    validate_package_name(pkg)
                    for pkg in _as_str_list(pkg_list, f"base.yaml.tags.{clean_tag}")
                )

        return BasePackages(all=all_pkgs, tags=tags_map)

    def parse_base_packages_file(self, path: Path) -> BasePackages:
        """Read and validate ``packages/base.yaml`` from disk."""
        if not path.is_file():
            raise ValidationError(f"base.yaml が見つかりません: {path}")
        return self.parse_base_packages_text(path.read_text(encoding="utf-8"))

    def validate_alert_text(
        self, raw_yaml: str, *, filename: str = "<alert>"
    ) -> AlertRuleFile:
        """Validate Prometheus alert rules YAML syntax and top-level ``groups``."""
        try:
            loaded = cast(object, yaml.safe_load(raw_yaml))
        except yaml.YAMLError as exc:
            raise ValidationError(
                f"アラートルール '{filename}' の YAML 構文が不正です: {exc}"
            ) from exc

        root = _as_mapping(loaded, filename)
        groups = root.get("groups")
        if not isinstance(groups, list):
            raise ValidationError(
                f"アラートルール '{filename}' には 'groups' リストが必要です"
            )
        return AlertRuleFile(filename=filename, content=raw_yaml)

    def parse_alerts_dir(self, alerts_dir: Path) -> tuple[AlertRuleFile, ...]:
        """Read and validate all ``*.yml`` / ``*.yaml`` files under ``alerts_dir``."""
        if not alerts_dir.is_dir():
            return ()
        files = sorted(
            {
                *alerts_dir.glob("*.yml"),
                *alerts_dir.glob("*.yaml"),
            },
            key=lambda p: p.name,
        )
        rules: list[AlertRuleFile] = []
        for path in files:
            raw = path.read_text(encoding="utf-8")
            rules.append(self.validate_alert_text(raw, filename=path.name))
        return tuple(rules)
