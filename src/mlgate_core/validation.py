"""Pure input validation, VM name normalization, and config scope resolution."""

import re
from collections.abc import Sequence, Set as AbstractSet
from dataclasses import dataclass
from typing import Literal

from mlgate_core.errors import ValidationError
from mlgate_core.ports import KeyInspector
from mlgate_core.types import ConfigScopeKind, SettingRecord

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
VM_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
REQUEST_DURATION_RE = re.compile(r"^(\d+)([mhdw])$")
GRACE_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
MIN_RSA_KEY_BITS = 2048

BASE_RESERVED_USERNAMES: frozenset[str] = frozenset(
    {
        "root",
        "ubuntu",
        "debian",
        "admin",
        "gop",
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

# Non-email Tailscale IdP login suffixes (e.g. ``username@github``, ``username@passkey``).
TAILSCALE_IDP_LOGIN_DOMAINS: frozenset[str] = frozenset({"github", "passkey"})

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
    "non_negative_int",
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


CONFIG_SPECS: dict[str, ConfigKeySpec] = {
    "request.default_duration": ConfigKeySpec(
        key="request.default_duration",
        default_value="1d",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="duration",
    ),
    "request.min_duration": ConfigKeySpec(
        key="request.min_duration",
        default_value="1h",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="duration",
    ),
    "request.max_duration": ConfigKeySpec(
        key="request.max_duration",
        default_value="14d",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="duration",
    ),
    "vm.max_per_user": ConfigKeySpec(
        key="vm.max_per_user",
        default_value="5",
        allowed_scopes=frozenset({"global"}),
        value_kind="positive_int",
    ),
    "vm.max_vcpus": ConfigKeySpec(
        key="vm.max_vcpus",
        default_value="0",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="non_negative_int",
    ),
    "vm.max_ram_gb": ConfigKeySpec(
        key="vm.max_ram_gb",
        default_value="0",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="non_negative_int",
    ),
    "notify.expiring_before": ConfigKeySpec(
        key="notify.expiring_before",
        default_value="1h",
        allowed_scopes=frozenset({"global", "flavor", "node"}),
        value_kind="duration_or_zero",
    ),
    "shutdown.timeout": ConfigKeySpec(
        key="shutdown.timeout",
        default_value="120s",
        allowed_scopes=frozenset({"global", "node"}),
        value_kind="grace_duration",
    ),
    "delete.grace_days": ConfigKeySpec(
        key="delete.grace_days",
        default_value="30",
        allowed_scopes=frozenset({"global"}),
        value_kind="positive_int",
    ),
    "keys.max_per_user": ConfigKeySpec(
        key="keys.max_per_user",
        default_value="10",
        allowed_scopes=frozenset({"global"}),
        value_kind="positive_int",
    ),
    "templates.rebuild_interval": ConfigKeySpec(
        key="templates.rebuild_interval",
        default_value="7d",
        allowed_scopes=frozenset({"global", "node"}),
        value_kind="duration_or_zero",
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


def validate_username(username: str, *, admin_user: str = "gop") -> str:
    """Validate Linux/ML-cluster username format and reserved word rules."""
    cleaned = username.strip()
    if not USERNAME_RE.match(cleaned):
        raise ValidationError(
            "ユーザー名は英小文字で始まり、英小文字・数字・'_'・'-' の 1〜32 文字にしてください"
        )
    reserved = BASE_RESERVED_USERNAMES | {admin_user}
    if cleaned in reserved:
        raise ValidationError(f"ユーザー名 '{cleaned}' は予約語のため使用できません")
    return cleaned


def is_tailscale_idp_login(login_name: str) -> bool:
    """Return whether ``login_name`` uses a non-email Tailscale IdP suffix (e.g. ``@github``)."""
    local, sep, domain = login_name.strip().partition("@")
    return bool(local) and sep == "@" and domain.lower() in TAILSCALE_IDP_LOGIN_DOMAINS


def validate_ts_email(email: str) -> str:
    """Validate Tailscale login name (email address or ``@github`` / ``@passkey``)."""
    cleaned = email.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValidationError("Tailscale のアカウント（メールアドレス等）が不正です")
    parts = cleaned.split("@")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValidationError(
            "Tailscale のアカウント形式が正しくありません"
            "（メールアドレス、または `username@github` / `username@passkey` を指定してください）"
        )
    domain = parts[1]
    if domain.lower() in TAILSCALE_IDP_LOGIN_DOMAINS:
        return cleaned
    if (
        "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
    ):
        raise ValidationError(
            "Tailscale のアカウントのドメインが不正です"
            "（メールアドレス、または `username@github` / `username@passkey` を指定してください）"
        )
    return cleaned


def normalize_vm_name(
    username: str,
    raw_name: str | None,
    existing_names: AbstractSet[str],
) -> str:
    """Normalize or auto-number a tenant VM name as ``<dns-username>-<slug>``.

    Proxmox VE VM names must be valid RFC 1123 DNS labels (1-63 chars of
    ``[a-z0-9-]``, starting and ending with ``[a-z0-9]``). Both ``username``
    prefixes and user-supplied slugs have uppercase lowercased and ``_``
    converted to ``-`` so inputs such as ``g_s_n`` normalize cleanly while
    keeping the POSIX/SMB username unchanged.
    """
    prefix = f"{username.lower().replace('_', '-')}-"
    if raw_name is None or not raw_name.strip():
        idx = 1
        while True:
            candidate = f"{prefix}{idx}"
            if candidate not in existing_names:
                if not VM_NAME_RE.match(candidate):
                    raise ValidationError(f"VM 名 '{candidate}' が長すぎます")
                return candidate
            idx += 1

    cleaned = raw_name.strip()
    normalized = cleaned.lower().replace("_", "-")
    slug = (
        normalized.removeprefix(prefix) if normalized.startswith(prefix) else normalized
    )
    if not slug or not VM_NAME_RE.match(slug):
        raise ValidationError(
            f"VM 名 '{cleaned}' は英数字で始まり英数字で終わる英数字・'-'・'_' の形式で指定してください"
        )
    candidate = f"{prefix}{slug}"
    if not VM_NAME_RE.match(candidate):
        raise ValidationError(
            f"VM 名 '{candidate}' は 63 文字以内の英小文字・数字・'-' にしてください"
        )
    return candidate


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
            inspected.bits < MIN_RSA_KEY_BITS
        ):
            results.append(
                ParsedKeyLine(
                    line_number=line_number,
                    ok=False,
                    error=(
                        f"RSA 鍵は {MIN_RSA_KEY_BITS} bit 以上が必要です"
                        f"（{inspected.bits} bit）"
                    ),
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


def parse_duration(
    raw: str,
    *,
    allow_seconds: bool = False,
    allow_zero: bool = False,
) -> int:
    """Parse duration text into seconds (case-insensitive units)."""
    cleaned = raw.strip().lower()
    if allow_zero and cleaned == "0":
        return 0
    if allow_seconds:
        pattern = GRACE_DURATION_RE
        units_label = "s / m / h / d / w"
    else:
        pattern = REQUEST_DURATION_RE
        units_label = "m / h / d / w"

    match = pattern.match(cleaned)
    if match is None:
        extra = " または '0'" if allow_zero else ""
        raise ValidationError(
            f"期間 '{raw.strip()}' が不正です（単位: {units_label}{extra}）"
        )
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        raise ValidationError("期間は 1 以上を指定してください")
    return amount * _UNIT_SECONDS[unit]


def format_duration(seconds: int) -> str:
    """Format integer seconds into a concise Japanese duration string."""
    if seconds <= 0:
        return "0秒"
    if seconds % 604800 == 0 and seconds >= 604800:
        return f"{seconds // 604800}週間"
    if seconds >= 86400:
        days = seconds // 86400
        rem_hours = (seconds % 86400) // 3600
        return f"{days}日{rem_hours}時間" if rem_hours else f"{days}日"
    if seconds >= 3600:
        hours = seconds // 3600
        rem_min = (seconds % 3600) // 60
        return f"{hours}時間{rem_min}分" if rem_min else f"{hours}時間"
    if seconds >= 60:
        return f"{seconds // 60}分"
    return f"{seconds}秒"


def validate_config_value(key: str, raw_value: str) -> str:
    """Validate a ``/config`` value against its key schema and return normalized str."""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")
    cleaned = raw_value.strip()
    if spec.value_kind == "duration":
        parse_duration(cleaned, allow_seconds=False, allow_zero=False)
        return cleaned.lower()
    if spec.value_kind == "duration_or_zero":
        parse_duration(cleaned, allow_seconds=False, allow_zero=True)
        return cleaned.lower()
    if spec.value_kind == "grace_duration":
        parse_duration(cleaned, allow_seconds=True, allow_zero=False)
        return cleaned.lower()
    if spec.value_kind == "non_negative_int":
        if not cleaned.isdigit():
            raise ValidationError(
                f"'{key}' は 0 以上の整数を指定してください（0 = ノード上限）"
            )
        return str(int(cleaned))
    if not cleaned.isdigit() or int(cleaned) < 1:
        raise ValidationError(f"'{key}' は 1 以上の整数を指定してください")
    return str(int(cleaned))


def parse_setting_seconds(key: str, raw_value: str) -> int:
    """Convert a stored duration setting string into integer seconds."""
    spec = CONFIG_SPECS[key]
    if spec.value_kind == "duration":
        return parse_duration(raw_value, allow_seconds=False, allow_zero=False)
    if spec.value_kind == "duration_or_zero":
        return parse_duration(raw_value, allow_seconds=False, allow_zero=True)
    if spec.value_kind == "grace_duration":
        return parse_duration(raw_value, allow_seconds=True, allow_zero=False)
    raise ValidationError(f"キー '{key}' は期間ではありません")


def normalize_config_scope(
    raw_scope: str | None,
    *,
    flavor_names: AbstractSet[str] = frozenset(),
    node_names: AbstractSet[str] = frozenset(),
    key: str | None = None,
) -> str:
    """Validate and normalize a ``/config`` scope (``*``, ``flavor:<name>``, ``node:<name>``)."""
    if raw_scope is None or raw_scope.strip() in {"", "*", "global"}:
        return "*"
    cleaned = raw_scope.strip()

    if cleaned.startswith("flavor:"):
        flavor_name = cleaned.removeprefix("flavor:").strip()
        if not flavor_name or (flavor_names and flavor_name not in flavor_names):
            raise ValidationError(f"不明な Flavor スコープです: '{cleaned}'")
        scope_kind: ConfigScopeKind = "flavor"
        normalized = f"flavor:{flavor_name}"
    elif cleaned.startswith("node:"):
        node_name = cleaned.removeprefix("node:").strip()
        if not node_name or (node_names and node_name not in node_names):
            raise ValidationError(f"不明なノードスコープです: '{cleaned}'")
        scope_kind = "node"
        normalized = f"node:{node_name}"
    elif cleaned in node_names:
        scope_kind = "node"
        normalized = f"node:{cleaned}"
    elif cleaned in flavor_names:
        scope_kind = "flavor"
        normalized = f"flavor:{cleaned}"
    else:
        raise ValidationError(
            f"不明なスコープです: '{cleaned}'（'*', 'flavor:<name>', 'node:<name>' を指定してください）"
        )

    if key is not None:
        spec = CONFIG_SPECS.get(key)
        if spec is None:
            raise ValidationError(f"不明な設定キーです: '{key}'")
        if scope_kind not in spec.allowed_scopes:
            raise ValidationError(
                f"設定キー '{key}' はスコープ '{normalized}' では設定できません"
            )
    return normalized


def resolve_setting(
    key: str,
    settings: Sequence[SettingRecord],
    *,
    node: str | None = None,
    flavor: str | None = None,
) -> tuple[str, str]:
    """Resolve ``(value, source_scope)`` via ``node:<node>`` -> ``flavor:<flavor>`` -> ``*`` -> ``default``."""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    by_scope: dict[str, str] = {
        rec.scope: rec.value for rec in settings if rec.key == key
    }

    if node:
        node_scope = f"node:{node}"
        if node_scope in by_scope:
            return by_scope[node_scope], node_scope
    if flavor:
        flavor_scope = f"flavor:{flavor}"
        if flavor_scope in by_scope:
            return by_scope[flavor_scope], flavor_scope
    if "*" in by_scope:
        return by_scope["*"], "*"
    return spec.default_value, "default"


def validate_duration_ranges(
    settings: Sequence[SettingRecord],
    *,
    flavor_names: AbstractSet[str] = frozenset(),
    node_names: AbstractSet[str] = frozenset(),
) -> None:
    """Verify ``min_duration <= default_duration <= max_duration`` across all scopes."""
    check_targets: list[tuple[str | None, str | None, str]] = [(None, None, "*")]
    for fname in sorted(flavor_names):
        check_targets.append((None, fname, f"flavor:{fname}"))
    for nname in sorted(node_names):
        check_targets.append((nname, None, f"node:{nname}"))
    for nname in sorted(node_names):
        for fname in sorted(flavor_names):
            check_targets.append((nname, fname, f"node:{nname} / flavor:{fname}"))

    for node_name, flavor_name, label in check_targets:
        min_raw, _ = resolve_setting(
            "request.min_duration", settings, node=node_name, flavor=flavor_name
        )
        default_raw, _ = resolve_setting(
            "request.default_duration", settings, node=node_name, flavor=flavor_name
        )
        max_raw, _ = resolve_setting(
            "request.max_duration", settings, node=node_name, flavor=flavor_name
        )
        min_s = parse_setting_seconds("request.min_duration", min_raw)
        default_s = parse_setting_seconds("request.default_duration", default_raw)
        max_s = parse_setting_seconds("request.max_duration", max_raw)
        if not (min_s <= default_s <= max_s):
            raise ValidationError(
                f"スコープ '{label}' の期間設定が整合しません"
                f"（min={min_raw} <= default={default_raw} <= max={max_raw}）"
            )
