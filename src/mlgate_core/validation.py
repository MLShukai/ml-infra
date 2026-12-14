"""Pure input validation, target selector expansion, and config scope resolution."""

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from mlgate_core.errors import ConflictError, StateError, ValidationError
from mlgate_core.ports import KeyInspector
from mlgate_core.types import (
    ConfigScopeKind,
    Machine,
    MachineState,
    SettingRecord,
    StorageConfigDef,
    StorageHomeDef,
    StorageVolumeDef,
)

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
STORAGE_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_STORAGE_DEVICE_RE = re.compile(r"^/dev/[A-Za-z0-9._:+/-]+$")
_STORAGE_MOUNTPOINT_RE = re.compile(r"^/[A-Za-z0-9._:+/-]+$")
REQUEST_DURATION_RE = re.compile(r"^(\d+)([hdw])$")
CONFIG_DURATION_RE = re.compile(r"^(\d+)([mhdw])$")
GRACE_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")

RESERVED_STORAGE_VOLUME_NAMES: frozenset[str] = frozenset(
    {"all", "lost+found", "nas", "datasets"}
)
ALLOWED_STORAGE_FSTYPES: frozenset[str] = frozenset({"ext4", "xfs", "btrfs"})
_RESERVED_STORAGE_MOUNTPOINTS: frozenset[str] = frozenset(
    {
        "/",
        "/home",
        "/boot",
        "/etc",
        "/var",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/dev",
        "/proc",
        "/sys",
        "/run",
        "/tmp",
        "/root",
        "/nas",
        "/nas-admin",
    }
)
_FORBIDDEN_STORAGE_MOUNTPOINT_ROOTS: tuple[str, ...] = (
    "/boot",
    "/etc",
    "/home",
    "/nas",
    "/nas-admin",
    "/dev",
    "/proc",
    "/sys",
    "/run",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/root",
    "/tmp",
)

BASE_RESERVED_USERNAMES: frozenset[str] = frozenset(
    {
        "root",
        "admin",
        "mlgate",
        "nobody",
        "daemon",
        "bin",
        "sys",
        "sync",
        "games",
        "man",
        "lp",
        "mail",
        "news",
        "uucp",
        "proxy",
        "www-data",
        "backup",
        "list",
        "irc",
        "gnats",
        "sshd",
        "docker",
        "systemd-journal",
        "mlusers",
    }
)

ALLOWED_SSH_KEY_TYPES: frozenset[str] = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
        "ssh-rsa",
    }
)

_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}

type ConfigValueKind = Literal[
    "duration",
    "positive_int",
    "duration_or_zero",
    "grace_duration",
]


@dataclass(frozen=True, slots=True)
class ConfigKeySpec:
    """Metadata and validation policy for a ``/config`` setting key."""

    key: str
    default_value: str
    allowed_scopes: frozenset[ConfigScopeKind]
    value_kind: ConfigValueKind
    machine_pushed: bool


CONFIG_SPECS: dict[str, ConfigKeySpec] = {
    "request.default_duration": ConfigKeySpec(
        key="request.default_duration",
        default_value="1d",
        allowed_scopes=frozenset({"global", "tag", "machine"}),
        value_kind="duration",
        machine_pushed=False,
    ),
    "request.min_duration": ConfigKeySpec(
        key="request.min_duration",
        default_value="1h",
        allowed_scopes=frozenset({"global", "tag", "machine"}),
        value_kind="duration",
        machine_pushed=False,
    ),
    "request.max_duration": ConfigKeySpec(
        key="request.max_duration",
        default_value="14d",
        allowed_scopes=frozenset({"global", "tag", "machine"}),
        value_kind="duration",
        machine_pushed=False,
    ),
    "delete.grace_days": ConfigKeySpec(
        key="delete.grace_days",
        default_value="30",
        allowed_scopes=frozenset({"global"}),
        value_kind="positive_int",
        machine_pushed=False,
    ),
    "keys.max_per_user": ConfigKeySpec(
        key="keys.max_per_user",
        default_value="10",
        allowed_scopes=frozenset({"global"}),
        value_kind="positive_int",
        machine_pushed=False,
    ),
    "notify.expiring_before": ConfigKeySpec(
        key="notify.expiring_before",
        default_value="1h",
        allowed_scopes=frozenset({"global", "tag", "machine"}),
        value_kind="duration_or_zero",
        machine_pushed=True,
    ),
    "kill.term_grace": ConfigKeySpec(
        key="kill.term_grace",
        default_value="10s",
        allowed_scopes=frozenset({"global", "tag", "machine"}),
        value_kind="grace_duration",
        machine_pushed=True,
    ),
}


@dataclass(frozen=True, slots=True)
class ParsedKeyLine:
    """Validated or rejected single line from SSH key input."""

    line_number: int
    ok: bool
    normalized_key: str | None = None
    comment: str | None = None
    fingerprint: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TagConfigConflict:
    """Detected ambiguity when a machine inherits >=2 tag overrides for one key."""

    machine: str
    key: str
    conflicting_tags: tuple[str, ...]


def validate_username(username: str, *, admin_user: str = "gop") -> str:
    """Validate Linux/ML-cluster username format and reserved word rules."""
    cleaned = username.strip()
    if not USERNAME_RE.match(cleaned):
        raise ValidationError(
            "ユーザー名は英小文字で始まり、英小文字・数字・'_'・'-' の 2〜32 文字にしてください"
        )
    reserved = BASE_RESERVED_USERNAMES | {admin_user}
    if cleaned in reserved:
        raise ValidationError(f"ユーザー名 '{cleaned}' は予約語のため使用できません")
    return cleaned


def validate_ts_email(email: str) -> str:
    """Validate Tailscale invitation email address."""
    cleaned = email.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValidationError("Tailscale のメールアドレスが不正です")
    parts = cleaned.split("@")
    if len(parts) != 2 or not parts[0] or "." not in parts[1]:
        raise ValidationError("Tailscale のメールアドレスの形式が正しくありません")
    local, domain = parts
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise ValidationError("Tailscale のメールアドレスのドメインが不正です")
    if not local:
        raise ValidationError("Tailscale のメールアドレスが不正です")
    return cleaned


def validate_tag_name(tag: str, *, machine_names: frozenset[str] = frozenset()) -> str:
    """Validate group tag naming rules."""
    cleaned = tag.strip()
    if not TAG_RE.match(cleaned):
        raise ValidationError(
            f"タグ名 '{cleaned}' は英小文字・数字・'-' の 1〜32 文字にしてください"
        )
    if cleaned == "all":
        raise ValidationError("タグ名 'all' は予約語のため使用できません")
    if cleaned in machine_names:
        raise ValidationError(f"タグ名 '{cleaned}' はマシン名と同じため使用できません")
    return cleaned


def validate_package_name(name: str) -> str:
    """Validate Debian/apt package name."""
    cleaned = name.strip()
    if not PACKAGE_NAME_RE.match(cleaned):
        raise ValidationError(f"パッケージ名 '{cleaned}' の形式が不正です")
    return cleaned


def validate_storage_volume_name(name: str) -> str:
    """Validate per-machine storage volume identifier used for ``~/<name>``."""
    cleaned = name.strip()
    if not STORAGE_VOLUME_NAME_RE.match(cleaned):
        raise ValidationError(
            f"ボリューム名 '{cleaned}' は英小文字・数字で始まり、英小文字・数字・'_'・'-' の 1〜32 文字にしてください"
        )
    if cleaned in RESERVED_STORAGE_VOLUME_NAMES:
        raise ValidationError(f"ボリューム名 '{cleaned}' は予約語のため使用できません")
    return cleaned


def validate_storage_fstype(fstype: str) -> str:
    """Validate supported Linux filesystem type for machine storage."""
    cleaned = fstype.strip()
    if cleaned not in ALLOWED_STORAGE_FSTYPES:
        allowed = ", ".join(sorted(ALLOWED_STORAGE_FSTYPES))
        raise ValidationError(
            f"ファイルシステム '{cleaned}' は未対応です（許可: {allowed}）"
        )
    return cleaned


def validate_storage_device(device: str) -> str:
    """Validate block device path under ``/dev/`` without path traversal."""
    cleaned = device.strip()
    if ".." in cleaned.split("/"):
        raise ValidationError(f"デバイスパス '{cleaned}' に '..' は使用できません")
    if (
        not cleaned.startswith("/dev/")
        or len(cleaned) <= 5
        or not _STORAGE_DEVICE_RE.match(cleaned)
    ):
        raise ValidationError(
            f"デバイスパス '{cleaned}' は '/dev/...' 形式の安全なパスである必要があります"
        )
    normalized = posixpath.normpath(cleaned)
    if (
        not normalized.startswith("/dev/")
        or len(normalized) <= 5
        or not _STORAGE_DEVICE_RE.match(normalized)
    ):
        raise ValidationError(
            f"デバイスパス '{cleaned}' は '/dev/...' 形式の安全なパスである必要があります"
        )
    return normalized


def validate_storage_mountpoint(mountpoint: str) -> str:
    """Validate absolute non-system mountpoint path without path traversal."""
    cleaned = mountpoint.strip()
    if ".." in cleaned.split("/"):
        raise ValidationError(f"マウントポイント '{cleaned}' に '..' は使用できません")
    if not cleaned.startswith("/") or not _STORAGE_MOUNTPOINT_RE.match(cleaned):
        raise ValidationError(
            f"マウントポイント '{cleaned}' は '/' から始まる安全な絶対パスである必要があります"
        )
    normalized = posixpath.normpath(cleaned)
    if normalized.startswith("//"):
        raise ValidationError(f"マウントポイント '{cleaned}' の形式が不正です")
    if normalized in _RESERVED_STORAGE_MOUNTPOINTS or any(
        normalized == root or normalized.startswith(f"{root}/")
        for root in _FORBIDDEN_STORAGE_MOUNTPOINT_ROOTS
    ):
        raise ValidationError(
            f"マウントポイント '{normalized}' はシステム領域のため指定できません"
        )
    return normalized


def validate_storage_config(storage: StorageConfigDef) -> StorageConfigDef:
    """Validate and normalize a machine ``StorageConfigDef``."""
    seen_devices: set[str] = set()
    seen_names: set[str] = set()
    seen_mountpoints: set[str] = {"/home"}

    validated_home: StorageHomeDef | None = None
    if storage.home is not None:
        home_device = validate_storage_device(storage.home.device)
        home_fstype = validate_storage_fstype(storage.home.fstype)
        seen_devices.add(home_device)
        validated_home = StorageHomeDef(device=home_device, fstype=home_fstype)

    validated_volumes: list[StorageVolumeDef] = []
    for vol in storage.volumes:
        name = validate_storage_volume_name(vol.name)
        device = validate_storage_device(vol.device)
        mountpoint = validate_storage_mountpoint(vol.mountpoint)
        fstype = validate_storage_fstype(vol.fstype)

        if name in seen_names:
            raise ValidationError(f"ストレージボリューム名 '{name}' が重複しています")
        if device in seen_devices:
            raise ValidationError(f"ストレージデバイス '{device}' が重複しています")
        if mountpoint in seen_mountpoints:
            raise ValidationError(f"マウントポイント '{mountpoint}' が重複しています")

        seen_names.add(name)
        seen_devices.add(device)
        seen_mountpoints.add(mountpoint)
        validated_volumes.append(
            StorageVolumeDef(
                name=name,
                device=device,
                mountpoint=mountpoint,
                fstype=fstype,
            )
        )

    return StorageConfigDef(home=validated_home, volumes=tuple(validated_volumes))


def parse_ssh_keys(raw_keys: str, key_inspector: KeyInspector) -> list[ParsedKeyLine]:
    """Validate multi-line SSH public keys line-by-line via ``KeyInspector``."""
    results: list[ParsedKeyLine] = []
    for line_number, raw_line in enumerate(raw_keys.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        key_type = tokens[0]
        if key_type not in ALLOWED_SSH_KEY_TYPES:
            results.append(
                ParsedKeyLine(
                    line_number=line_number,
                    ok=False,
                    error=(
                        "先頭オプション付き、または非対応の鍵形式です"
                        f"（許可: {', '.join(sorted(ALLOWED_SSH_KEY_TYPES))}）"
                    ),
                )
            )
            continue
        if len(tokens) < 2:
            results.append(
                ParsedKeyLine(
                    line_number=line_number,
                    ok=False,
                    error="公開鍵のデータ本体が不足しています",
                )
            )
            continue
        try:
            inspected = key_inspector.inspect(stripped)
        except (ValidationError, ValueError, RuntimeError) as exc:
            results.append(
                ParsedKeyLine(
                    line_number=line_number,
                    ok=False,
                    error=f"鍵の検証に失敗しました: {exc}",
                )
            )
            continue

        algo_lower = inspected.algorithm.lower()
        if (key_type == "ssh-rsa" or algo_lower in {"rsa", "ssh-rsa"}) and (
            inspected.bits < 3072
        ):
            results.append(
                ParsedKeyLine(
                    line_number=line_number,
                    ok=False,
                    error=f"RSA 鍵は 3072 bit 以上が必要です（{inspected.bits} bit）",
                )
            )
            continue

        base64_part = inspected.base64_data or tokens[1]
        comment = inspected.comment
        if comment is None and len(tokens) >= 3:
            comment = " ".join(tokens[2:])
        normalized = f"{key_type} {base64_part}"
        results.append(
            ParsedKeyLine(
                line_number=line_number,
                ok=True,
                normalized_key=normalized,
                comment=comment,
                fingerprint=inspected.fingerprint,
            )
        )
    return results


def parse_request_duration(raw: str, *, allow_minutes: bool = False) -> int:
    """Parse ``/request`` duration into seconds (``h/d/w``, or ``m/h/d/w`` if allowed)."""
    cleaned = raw.strip()
    pattern = CONFIG_DURATION_RE if allow_minutes else REQUEST_DURATION_RE
    match = pattern.match(cleaned)
    if match is None:
        if allow_minutes:
            raise ValidationError(
                "期間は '5m', '12h', '2d', '1w' の形式で指定してください（単位: m / h / d / w）"
            )
        raise ValidationError(
            "期間は '12h', '2d', '1w' の形式で指定してください（単位: h / d / w）"
        )
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        raise ValidationError("期間は 1 以上を指定してください")
    return amount * _UNIT_SECONDS[unit]


def parse_config_duration(
    raw: str, *, allow_zero: bool = False, allow_seconds: bool = False
) -> int:
    """Parse ``/config`` duration value into seconds."""
    cleaned = raw.strip()
    if allow_zero and cleaned == "0":
        return 0
    pattern = GRACE_DURATION_RE if allow_seconds else CONFIG_DURATION_RE
    match = pattern.match(cleaned)
    if match is None:
        units = "s / m / h / d / w" if allow_seconds else "m / h / d / w"
        extra = " または '0'" if allow_zero else ""
        raise ValidationError(f"期間 '{cleaned}' が不正です（単位: {units}{extra}）")
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        raise ValidationError("期間は 1 以上を指定してください")
    return amount * _UNIT_SECONDS[unit]


def validate_config_value(key: str, raw_value: str) -> str:
    """Validate a ``/config`` value against its key schema and return normalized str."""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")
    cleaned = raw_value.strip()
    if spec.value_kind == "duration":
        parse_config_duration(cleaned, allow_zero=False, allow_seconds=False)
        return cleaned
    if spec.value_kind == "duration_or_zero":
        parse_config_duration(cleaned, allow_zero=True, allow_seconds=False)
        return cleaned
    if spec.value_kind == "grace_duration":
        parse_config_duration(cleaned, allow_zero=False, allow_seconds=True)
        return cleaned
    # positive_int
    if not cleaned.isdigit() or int(cleaned) < 1:
        raise ValidationError(f"'{key}' は 1 以上の整数を指定してください")
    return str(int(cleaned))


def parse_setting_seconds(key: str, raw_value: str) -> int:
    """Convert a stored duration setting string into integer seconds."""
    spec = CONFIG_SPECS[key]
    if spec.value_kind == "duration":
        return parse_config_duration(raw_value, allow_zero=False, allow_seconds=False)
    if spec.value_kind == "duration_or_zero":
        return parse_config_duration(raw_value, allow_zero=True, allow_seconds=False)
    if spec.value_kind == "grace_duration":
        return parse_config_duration(raw_value, allow_zero=False, allow_seconds=True)
    raise ValidationError(f"キー '{key}' は期間ではありません")


def expand_target_selector(
    selector: str,
    machines: Sequence[Machine],
    *,
    require_shared: bool = False,
    shared_only_for_all: bool = True,
    allowed_states: frozenset[MachineState] = frozenset({"active"}),
) -> list[Machine]:
    """Expand comma-separated target tokens while preserving machine order."""
    cleaned = selector.strip()
    if not cleaned:
        raise ValidationError("対象マシンを指定してください")

    ordered = sorted(machines, key=lambda m: (m.sort_order, m.name))
    by_name: dict[str, Machine] = {m.name: m for m in ordered}
    selected_names: set[str] = set()

    tokens = [part.strip() for part in cleaned.split(",")]
    if any(not tok for tok in tokens):
        raise ValidationError(f"対象指定の形式が不正です: '{selector}'")

    for token in tokens:
        if token == "all":
            matched = [
                m
                for m in ordered
                if m.state in allowed_states
                and ((not shared_only_for_all and not require_shared) or m.shared)
            ]
            selected_names.update(m.name for m in matched)
        elif token.startswith("tag:"):
            tag_expr = token.removeprefix("tag:")
            required_tags = [t.strip() for t in tag_expr.split("+")]
            if not required_tags or any(not t for t in required_tags):
                raise ValidationError(f"タグ指定の形式が不正です: '{token}'")
            for tag_name in required_tags:
                validate_tag_name(tag_name)
            matched = [
                m
                for m in ordered
                if m.state in allowed_states
                and (not require_shared or m.shared)
                and all(req in m.tags for req in required_tags)
            ]
            selected_names.update(m.name for m in matched)
        else:
            machine = by_name.get(token)
            if machine is None:
                raise ValidationError(f"不明なマシン名です: '{token}'")
            if machine.state not in allowed_states:
                raise StateError(
                    f"マシン '{token}' は現在利用できない状態です（state={machine.state}）"
                )
            if require_shared and not machine.shared:
                raise ValidationError(
                    f"マシン '{token}' は共用対象（shared=true）ではありません"
                )
            selected_names.add(machine.name)

    expanded = [m for m in ordered if m.name in selected_names]
    if not expanded:
        raise ValidationError(f"対象 '{selector}' に一致するマシンがありません")
    return expanded


def normalize_config_scope(
    raw_scope: str | None,
    machines: Sequence[Machine],
    *,
    key: str | None = None,
) -> str:
    """Validate and normalize a ``/config`` scope string."""
    if raw_scope is None or raw_scope.strip() in {"", "*", "global"}:
        return "*"
    cleaned = raw_scope.strip()
    machine_names = frozenset(m.name for m in machines)

    if cleaned.startswith("tag:"):
        tag_name = cleaned.removeprefix("tag:").strip()
        validated_tag = validate_tag_name(tag_name, machine_names=machine_names)
        scope_kind: ConfigScopeKind = "tag"
        normalized = f"tag:{validated_tag}"
    else:
        if cleaned not in machine_names:
            raise ValidationError(f"不明なマシンまたはスコープです: '{cleaned}'")
        scope_kind = "machine"
        normalized = cleaned

    if key is not None:
        spec = CONFIG_SPECS.get(key)
        if spec is None:
            raise ValidationError(f"不明な設定キーです: '{key}'")
        if scope_kind not in spec.allowed_scopes:
            raise ValidationError(
                f"設定キー '{key}' は全体（global）でのみ設定できます"
            )
    return normalized


def resolve_setting_for_machine(
    machine: Machine,
    key: str,
    settings: Sequence[SettingRecord],
    *,
    strict_tag_conflict: bool = True,
) -> tuple[str, str]:
    """Resolve ``(value, source_scope)`` following machine -> tag -> global -> default."""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    by_scope: dict[str, str] = {
        rec.scope: rec.value for rec in settings if rec.key == key
    }

    if machine.name in by_scope:
        return by_scope[machine.name], machine.name

    matched_tags: list[tuple[str, str]] = []
    for tag in machine.tags:
        tag_scope = f"tag:{tag}"
        if tag_scope in by_scope:
            matched_tags.append((tag, by_scope[tag_scope]))

    if len(matched_tags) >= 2:
        if strict_tag_conflict:
            tag_list = ", ".join(sorted(tag for tag, _ in matched_tags))
            raise ConflictError(
                f"マシン '{machine.name}' で設定 '{key}' のタグ上書きが競合しています: {tag_list}"
            )
        if "*" in by_scope:
            return by_scope["*"], "*"
        return spec.default_value, "default"

    if len(matched_tags) == 1:
        tag_name, val = matched_tags[0]
        return val, f"tag:{tag_name}"

    if "*" in by_scope:
        return by_scope["*"], "*"

    return spec.default_value, "default"


def find_config_tag_conflicts(
    machines: Sequence[Machine],
    settings: Sequence[SettingRecord],
    *,
    keys: frozenset[str] | None = None,
) -> list[TagConfigConflict]:
    """Detect machines that have >= 2 tag overrides for a setting key."""
    conflicts: list[TagConfigConflict] = []
    settings_by_key: dict[str, dict[str, str]] = {}
    for rec in settings:
        if keys is not None and rec.key not in keys:
            continue
        settings_by_key.setdefault(rec.key, {})[rec.scope] = rec.value

    for machine in machines:
        for key, scope_map in settings_by_key.items():
            matched = tuple(
                sorted(tag for tag in machine.tags if f"tag:{tag}" in scope_map)
            )
            if len(matched) >= 2:
                conflicts.append(
                    TagConfigConflict(
                        machine=machine.name,
                        key=key,
                        conflicting_tags=matched,
                    )
                )
    return conflicts


def validate_machine_duration_ranges(
    machines: Sequence[Machine],
    settings: Sequence[SettingRecord],
    *,
    strict_tag_conflict: bool = True,
) -> None:
    """Verify ``min_duration <= default_duration <= max_duration`` for each machine."""
    for machine in machines:
        min_raw, _ = resolve_setting_for_machine(
            machine,
            "request.min_duration",
            settings,
            strict_tag_conflict=strict_tag_conflict,
        )
        default_raw, _ = resolve_setting_for_machine(
            machine,
            "request.default_duration",
            settings,
            strict_tag_conflict=strict_tag_conflict,
        )
        max_raw, _ = resolve_setting_for_machine(
            machine,
            "request.max_duration",
            settings,
            strict_tag_conflict=strict_tag_conflict,
        )
        min_s = parse_setting_seconds("request.min_duration", min_raw)
        default_s = parse_setting_seconds("request.default_duration", default_raw)
        max_s = parse_setting_seconds("request.max_duration", max_raw)
        if not (min_s <= default_s <= max_s):
            raise ValidationError(
                f"マシン '{machine.name}' の期間設定が整合しません"
                f"（min={min_raw} <= default={default_raw} <= max={max_raw}）"
            )


def resolve_machine_config(
    machine: Machine, settings: Sequence[SettingRecord]
) -> dict[str, object]:
    """Build JSON payload for ``mlgate config-set`` on ``machine``."""
    expiring_raw, _ = resolve_setting_for_machine(
        machine, "notify.expiring_before", settings, strict_tag_conflict=False
    )
    grace_raw, _ = resolve_setting_for_machine(
        machine, "kill.term_grace", settings, strict_tag_conflict=False
    )
    return {
        "notify_expiring_before_s": parse_setting_seconds(
            "notify.expiring_before", expiring_raw
        ),
        "kill_term_grace_s": parse_setting_seconds("kill.term_grace", grace_raw),
        "gpu": machine.gpu,
        "remote_desktop": "remote-desktop" in machine.tags,
    }
