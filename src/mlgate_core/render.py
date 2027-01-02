"""Pure presentation functions converting core results into ``DiscordMessage`` specs."""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone

from mlgate_core.types import (
    ActionRowSpec,
    AddKeysResult,
    BackupResult,
    ButtonSpec,
    ChangeVmResult,
    CloneVmResult,
    ConfigListResult,
    ConfigResetResult,
    ConfigSetResult,
    DeleteUserResult,
    DesktopCredentials,
    DesktopInfoResult,
    DestroyVmResult,
    DiscordMessage,
    EmbedFieldSpec,
    EmbedSpec,
    ExtendVmResult,
    GpuPowerLimitCheckResult,
    ListKeysResult,
    MaintenanceResult,
    Node,
    NodeStatusEntry,
    NodeVisualStatus,
    OnboardNodeResult,
    PurgedUserSummary,
    PveInstallProbe,
    PveRescueReport,
    QueueSummaryEntry,
    ReadmeSyncResult,
    RebootNodeResult,
    RebuildNodeTemplatesResult,
    RegisterResult,
    RemoveKeyResult,
    RenameVmResult,
    RequestVmResult,
    RestartVmResult,
    RestoreUserResult,
    RetireNodeResult,
    SelectMenuSpec,
    SelectOptionSpec,
    ShutdownVmResult,
    StartVmResult,
    StatusDetailResult,
    StatusListResult,
    SyncMachinesResult,
    User,
    Vm,
    VmDiskUsage,
    VmStatusEntry,
    WipeExtraPoolResult,
)
from mlgate_core.validation import is_tailscale_idp_login

STATUS_PAGE_SIZE = 20
USERS_PAGE_SIZE = 10
_EMBED_DESC_SOFT_LIMIT = 3900

VISUAL_STATUS_ICON: dict[NodeVisualStatus, str] = {
    "down": "⚫",
    "maintenance": "🔧",
    "free": "🟢",
    "partial": "🟡",
    "full": "🔴",
}

_VISUAL_STATUS_LABEL: dict[NodeVisualStatus, str] = {
    "down": "応答なし",
    "maintenance": "メンテ中",
    "free": "全 GPU 空き",
    "partial": "一部空き",
    "full": "満杯",
}

_COLOR_INFO = 0x3498DB
_COLOR_SUCCESS = 0x2ECC71
_COLOR_WARNING = 0xF39C12
_COLOR_DANGER = 0xE74C3C
_JST = timezone(timedelta(hours=9), "JST")

_DM_BLOCKED_WARNING = (
    "\n\n⚠️ **注意**: DM を送信できませんでした。"
    "サーバーのメンバーからのダイレクトメッセージを受け取れる設定にしてください。"
)

_CONFIG_KEY_LABELS: dict[str, tuple[str, str]] = {
    "vm.max_per_user": ("1人あたりの VM 上限", " 台"),
    "vm.max_vcpus": ("1VMあたりの最大 vCPU（0=ノード上限）", " vCPU"),
    "vm.max_ram_gb": ("1VMあたりの最大 RAM（0=ノード上限）", " GB"),
    "request.min_duration": ("最小利用期間", ""),
    "request.default_duration": ("既定の利用期間", ""),
    "request.max_duration": ("最大利用期間", ""),
    "notify.expiring_before": ("期限切れ前の通知", ""),
    "keys.max_per_user": ("SSH 公開鍵の上限", " 本"),
    "shutdown.timeout": ("シャットダウン待機上限", ""),
    "delete.grace_days": ("アカウント削除猶予", " 日"),
    "templates.rebuild_interval": ("テンプレート自動更新間隔", ""),
}


def _apply_env_tag(msg: DiscordMessage, env_tag: str) -> DiscordMessage:
    tag = env_tag.strip()
    if not tag:
        return msg
    if msg.content:
        if msg.content.endswith(tag):
            return msg
        return DiscordMessage(
            content=f"{msg.content} {tag}",
            embeds=msg.embeds,
            components=msg.components,
            ephemeral=msg.ephemeral,
            suppress_mentions=msg.suppress_mentions,
        )
    if msg.embeds:
        embeds = list(msg.embeds)
        last = embeds[-1]
        footer = f"{last.footer} | {tag}" if last.footer else tag
        embeds[-1] = EmbedSpec(
            title=last.title,
            description=last.description,
            color=last.color,
            fields=last.fields,
            footer=footer,
        )
        return DiscordMessage(
            content=msg.content,
            embeds=tuple(embeds),
            components=msg.components,
            ephemeral=msg.ephemeral,
            suppress_mentions=msg.suppress_mentions,
        )
    return DiscordMessage(
        content=tag,
        embeds=msg.embeds,
        components=msg.components,
        ephemeral=msg.ephemeral,
        suppress_mentions=msg.suppress_mentions,
    )


def _format_remaining(expires: datetime | None, now: datetime) -> str:
    if expires is None:
        return "期限不明"
    total_s = max(0, int((expires - now).total_seconds()))
    if total_s >= 86400:
        days = total_s // 86400
        hours = (total_s % 86400) // 3600
        return f"残り{days}日{hours}時間" if hours else f"残り{days}日"
    if total_s >= 3600:
        hours = total_s // 3600
        return f"残り{hours}時間"
    minutes = max(1, total_s // 60)
    return f"残り{minutes}分"


def _format_down_elapsed(down_since_seconds: int | None) -> str:
    if down_since_seconds is None or down_since_seconds < 60:
        return "応答なし"
    if down_since_seconds >= 3600:
        hours = down_since_seconds // 3600
        return f"{hours}時間前から応答なし"
    minutes = down_since_seconds // 60
    return f"{minutes}分前から応答なし"


def _to_jst(dt: datetime) -> datetime:
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    return aware.astimezone(_JST)


def _format_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return _to_jst(dt).strftime("%Y-%m-%d %H:%M JST")


def _format_collected_time(dt: datetime) -> str:
    return _to_jst(dt).strftime("%H:%M JST")


def _format_gpu_quota_bracket(entry: NodeStatusEntry) -> str:
    if not entry.total_gpus:
        return "[GPU なし]"
    if entry.set_flavor_gpus:
        positive_reqs = [
            (gt, need) for gt, need in entry.set_flavor_gpus.items() if need > 0
        ]
        if positive_reqs:
            total_slots = min(
                entry.total_gpus.get(gt, 0) // need for gt, need in positive_reqs
            )
            free_slots = min(
                entry.free_gpus.get(gt, 0) // need for gt, need in positive_reqs
            )
            label = " + ".join(
                f"{gt}×{need}" if need > 1 else gt for gt, need in sorted(positive_reqs)
            )
            return f"[{label} 空き {free_slots}/{total_slots} (セット枠)]"
    if len(entry.total_gpus) == 1:
        gt, total = next(iter(entry.total_gpus.items()))
        free = entry.free_gpus.get(gt, 0)
        set_note = " (セット枠)" if entry.node.allow_flavors else ""
        return f"[{gt} 空き {free}/{total}{set_note}]"
    parts = [
        f"{gt}:{entry.free_gpus.get(gt, 0)}/{total}"
        for gt, total in sorted(entry.total_gpus.items())
    ]
    set_note = " (セット枠)" if entry.node.allow_flavors else ""
    return f"[{' + '.join(parts)}{set_note}]"


def format_vm_flavor_spec(
    flavor: str, vcpus: int | None = None, ram_gb: int | None = None
) -> str:
    """Format flavor name with optional custom ``vcpus`` / ``ram_gb`` suffix."""
    if vcpus is None and ram_gb is None:
        return flavor
    if vcpus is not None and ram_gb is not None:
        return f"{flavor} ({vcpus}c/{ram_gb}GB)"
    if vcpus is not None:
        return f"{flavor} ({vcpus}c)"
    return f"{flavor} ({ram_gb}GB)"


def _vm_flavor_label(vm: Vm) -> str:
    return format_vm_flavor_spec(vm.flavor, vm.vcpus, vm.ram_gb)


def _format_vm_gpu_short(entry: VmStatusEntry) -> str:
    if entry.vm.state == "running" and entry.vm.assigned_gpus == ():
        return "CPUのみ"
    metrics = entry.metrics
    if metrics is None or not metrics.gpus:
        return "—"
    avg_util = sum(g.utilization_ratio for g in metrics.gpus) / len(metrics.gpus)
    used_gb = sum(g.memory_used_bytes for g in metrics.gpus) / (1024**3)
    total_gb = sum(g.memory_total_bytes for g in metrics.gpus) / (1024**3)
    return f"GPU {avg_util * 100:.0f}%・{used_gb:.1f}/{total_gb:.0f}GB"


def _format_gb(num_bytes: int, *, decimals: int = 1) -> str:
    gb = num_bytes / (1024**3)
    if decimals == 0:
        return f"{gb:.0f}GB"
    return f"{gb:.1f}GB"


def _pool_short_label(pool: str) -> str:
    return "/" if pool == "local-zfs" else pool


def _format_vm_disk_short(disk: VmDiskUsage | None) -> str:
    if disk is None:
        return ""
    alloc = _format_gb(disk.allocated_bytes, decimals=0)
    if disk.used_bytes is None:
        return f"💾 割当 {alloc}"
    plus = "+" if disk.used_partial else ""
    used = _format_gb(disk.used_bytes)
    if len(disk.pools) > 1:
        parts = [
            f"{_pool_short_label(p.pool)}:"
            + (
                _format_gb(p.used_bytes)
                if p.used_bytes is not None
                else f"割当{_format_gb(p.allocated_bytes, decimals=0)}"
            )
            for p in disk.pools
        ]
        return f"💾 {used}{plus}/{alloc} ({', '.join(parts)})"
    return f"💾 {used}{plus}/{alloc}"


def _format_vm_disk_compact(disk: VmDiskUsage | None) -> str:
    if disk is None:
        return ""
    alloc = _format_gb(disk.allocated_bytes, decimals=0)
    if disk.used_bytes is None:
        return f"割当 {alloc}"
    plus = "+" if disk.used_partial else ""
    return f"{_format_gb(disk.used_bytes)}{plus}/{alloc}"


_CPU_TRADEMARK_RE = re.compile(r"\((?:R|TM|C)\)|[®™©]", re.IGNORECASE)
_CPU_CLOCK_RE = re.compile(r"\s*@\s*\d+(?:\.\d+)?\s*[GM]Hz\b.*$", re.IGNORECASE)
_CPU_WITH_IGPU_RE = re.compile(r"\s+(?:w/|with)\s+.+$", re.IGNORECASE)
_CPU_CORE_SUFFIX_RE = re.compile(r"\b\d+-Core\s+Processor\b", re.IGNORECASE)
_CPU_NOISE_WORDS_RE = re.compile(r"\b(?:Processor|APU|CPU)\b", re.IGNORECASE)
_CPU_GEN_PREFIX_RE = re.compile(r"^\s*\d+[a-z]{2}\s+Gen\s+", re.IGNORECASE)
_CPU_VENDOR_PREFIX_RE = re.compile(
    r"^\s*(?:AMD|Intel)\s+(?=(?:Ryzen|EPYC|Threadripper|Athlon|Core|Xeon|Pentium|Celeron)\b)",
    re.IGNORECASE,
)


def format_cpu_model_short(raw_model: str) -> str:
    """Shorten a verbose ``/proc/cpuinfo`` model string for compact display."""
    original = raw_model.strip()
    if not original:
        return ""
    cleaned = _CPU_TRADEMARK_RE.sub("", original)
    cleaned = _CPU_CLOCK_RE.sub("", cleaned)
    cleaned = _CPU_WITH_IGPU_RE.sub("", cleaned)
    cleaned = _CPU_CORE_SUFFIX_RE.sub("", cleaned)
    cleaned = _CPU_NOISE_WORDS_RE.sub("", cleaned)
    cleaned = _CPU_GEN_PREFIX_RE.sub("", cleaned)
    cleaned = _CPU_VENDOR_PREFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or original


def resolve_node_cpu_label(node: Node) -> str | None:
    """Resolve short CPU label for ``node`` (``cpu_label`` override > shortened ``cpu_model``)."""
    if node.cpu_label is not None and node.cpu_label.strip():
        return node.cpu_label.strip()
    if node.inventory is not None and node.inventory.cpu_model:
        short = format_cpu_model_short(node.inventory.cpu_model)
        if short:
            return short
    return None


def format_node_display_label(node: Node) -> str:
    """Format ``node`` for UI labels/autocompletes (``<name> (<cpu_label>)`` when known)."""
    cpu_label = resolve_node_cpu_label(node)
    if cpu_label:
        return f"{node.name} ({cpu_label})"
    return node.name


def _format_node_select_description(entry: NodeStatusEntry) -> str:
    status_label = _VISUAL_STATUS_LABEL[entry.visual_status]
    cpu_label = resolve_node_cpu_label(entry.node)
    if cpu_label:
        return f"{cpu_label}・{status_label}"[:100]
    return status_label


def _format_node_status_line(entry: NodeStatusEntry, now: datetime) -> str:
    icon = VISUAL_STATUS_ICON[entry.visual_status]
    bracket = _format_gpu_quota_bracket(entry)
    metrics = entry.metrics
    cpu_label = resolve_node_cpu_label(entry.node)

    if entry.visual_status == "down":
        down_s = metrics.down_since_seconds if metrics is not None else None
        cpu_part = f"  {cpu_label}" if cpu_label else ""
        return f"{icon} **{entry.node.name}** {bracket}{cpu_part}  {_format_down_elapsed(down_s)}"

    if entry.visual_status == "maintenance":
        detail = f"メンテ中（停止 {entry.stopped_count}）"
        cpu_part = f"  {cpu_label}" if cpu_label else ""
        return f"{icon} **{entry.node.name}** {bracket}{cpu_part}  {detail}"

    if entry.running_vms:
        vm_parts: list[str] = []
        for vm_entry in entry.running_vms:
            owner = (
                f"@{vm_entry.owner_username}" if vm_entry.owner_username else "unknown"
            )
            rem = _format_remaining(vm_entry.vm.expires_at, now)
            gpu_text = _format_vm_gpu_short(vm_entry)
            vm_parts.append(
                f"{owner} ({_vm_flavor_label(vm_entry.vm)} {rem} / {gpu_text})"
            )
        detail = ", ".join(vm_parts)
    else:
        detail = f"稼働 0・停止 {entry.stopped_count}"

    if entry.queued_start_count > 0:
        detail += f"・起動待ち {entry.queued_start_count}"

    compute_chunks: list[str] = []
    if cpu_label:
        compute_chunks.append(cpu_label)
    if entry.max_vcpus > 0 or entry.max_ram_gb > 0:
        compute_chunks.append(
            f"空き {entry.free_vcpus}/{entry.max_vcpus}c・"
            f"{entry.free_ram_gb}/{entry.max_ram_gb}GB"
        )
    compute_part = f"  {'・'.join(compute_chunks)}" if compute_chunks else ""
    return f"{icon} **{entry.node.name}** {bracket}{compute_part}  {detail}"


def _format_desktop_creds_block(
    creds: DesktopCredentials, *, vm_name: str | None = None
) -> str:
    reissue_cmd = f"/desktop {vm_name}" if vm_name else "/desktop <vm>"
    password_line = (
        f"- パスワード: `{creds.password}`"
        if creds.password
        else f"- パスワード: 変更なし（再発行は `{reissue_cmd}`）"
    )
    return (
        f"- ユーザー名: `{creds.username}`\n"
        f"{password_line}\n"
        f"- RDP: `{creds.ip}:{creds.rdp_port}`\n"
        f"- Sunshine Web UI: `https://{creds.ip}:{creds.sunshine_web_port}`"
    )


def _format_flavor_with_vram(
    flavor_name: str,
    flavor_vram_gb: Mapping[str, int] | None = None,
) -> str:
    if flavor_vram_gb is not None:
        vram = flavor_vram_gb.get(flavor_name)
        if vram is not None and vram > 0:
            return f"{flavor_name} (VRAM {vram}GB)"
    return flavor_name


def _build_cluster_summary_lines(
    queue_items: Sequence[QueueSummaryEntry],
    available_flavors: Sequence[str],
    *,
    available_flavor_vram_gb: Mapping[str, int] | None = None,
) -> list[str]:
    lines: list[str] = []
    if queue_items:
        grouped: dict[str, list[str]] = {}
        for q in queue_items:
            grouped.setdefault(q.gpu_label, []).append(f"@{q.username} {q.flavor}")
        q_parts = [
            f"{label} ({len(items)}件: {', '.join(items)})"
            for label, items in grouped.items()
        ]
        lines.append(f"予約待ち: {' / '.join(q_parts)}")
    else:
        lines.append("予約待ち: なし")

    if available_flavors:
        formatted = [
            _format_flavor_with_vram(fname, available_flavor_vram_gb)
            for fname in available_flavors
        ]
        lines.append(f"利用可能な枠 (Flavor): {', '.join(formatted)}")
    else:
        lines.append("利用可能な枠 (Flavor): 現在空きなし")
    return lines


# ---------------------------------------------------------------------------
# Status board & /status
# ---------------------------------------------------------------------------


def render_status_board_page(
    entries: Sequence[NodeStatusEntry],
    collected_at: datetime,
    *,
    queue_items: Sequence[QueueSummaryEntry] = (),
    available_flavors: Sequence[str] = (),
    available_flavor_vram_gb: Mapping[str, int] | None = None,
    page: int = 0,
    total_pages: int = 1,
    env_tag: str = "",
) -> DiscordMessage:
    """Render one page for the persistent ``#status`` board."""
    lines = [_format_node_status_line(e, collected_at) for e in entries]
    if lines:
        lines.append("")
        lines.extend(
            _build_cluster_summary_lines(
                queue_items,
                available_flavors,
                available_flavor_vram_gb=available_flavor_vram_gb,
            )
        )
    body = "\n".join(lines) if lines else "登録されているノードはありません。"
    page_suffix = f" ({page + 1}/{total_pages})" if total_pages > 1 else ""
    embed = EmbedSpec(
        title=f"ML クラスタ稼働状況{page_suffix}",
        description=body,
        color=_COLOR_INFO,
        footer=f"取得: {_format_collected_time(collected_at)}",
    )
    rows: list[ActionRowSpec] = [
        ActionRowSpec(
            components=(
                ButtonSpec(
                    label="自分の VM",
                    custom_id="board:mine",
                    style="secondary",
                ),
                ButtonSpec(
                    label="現在の設定",
                    custom_id="board:config",
                    style="secondary",
                ),
            )
        )
    ]
    if entries:
        options = tuple(
            SelectOptionSpec(
                label=entry.node.name,
                value=entry.node.name,
                description=_format_node_select_description(entry),
            )
            for entry in entries[:25]
        )
        rows.append(
            ActionRowSpec(
                components=(
                    SelectMenuSpec(
                        custom_id=f"board:detail:{page}",
                        placeholder="詳細を見るノードを選択",
                        options=options,
                    ),
                )
            )
        )
    return _apply_env_tag(
        DiscordMessage(
            embeds=(embed,),
            components=tuple(rows),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_status_list(
    result: StatusListResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral ``/status``, ``/status mine``, ``/status config``, or ``/status users``."""
    if result.mode == "config":
        lines: list[str] = []
        for item in result.config_items:
            label, unit = _CONFIG_KEY_LABELS.get(item.key, (item.key, ""))
            default_note = (
                f"（既定: `{item.default_value}`）"
                if item.value != item.default_value
                else ""
            )
            lines.append(
                f"- {label} (`{item.key}`): `{item.value}`{unit}{default_note}"
            )
        if result.config_overrides:
            lines.append("")
            lines.append("**個別上書き（Flavor / ノード）**")
            for ov in result.config_overrides:
                lines.append(f"- `{ov.scope}` / `{ov.key}` = `{ov.value}`")
        if result.flavor_limits:
            lines.append("")
            lines.append("**Flavor ごとのカスタム割当上限（既定 / 1VM 最大）**")
            current_len = sum(len(ln) + 1 for ln in lines)
            for fl in result.flavor_limits:
                vram_part = (
                    f" (VRAM {fl.vram_gb}GB)"
                    if fl.vram_gb is not None and fl.vram_gb > 0
                    else ""
                )
                if fl.max_vcpus is not None and fl.max_ram_gb is not None:
                    max_part = f" → 最大 `{fl.max_vcpus}c / {fl.max_ram_gb}GB`"
                else:
                    max_part = ""
                fl_line = (
                    f"- `{fl.name}`{vram_part}: "
                    f"既定 `{fl.default_vcpus}c / {fl.default_ram_gb}GB`{max_part}"
                )
                if current_len + len(fl_line) + 1 > _EMBED_DESC_SOFT_LIMIT:
                    lines.append("…（表示上限に達したため一部省略）")
                    break
                lines.append(fl_line)
                current_len += len(fl_line) + 1
        body = "\n".join(lines) if lines else "表示できる設定はありません。"
        embed = EmbedSpec(
            title="現在のクラスタ設定",
            description=body,
            color=_COLOR_INFO,
            footer=f"取得: {_format_collected_time(result.collected_at)}",
        )
        rows = (
            ActionRowSpec(
                components=(
                    ButtonSpec(
                        label="更新",
                        custom_id="status:refresh:config:0",
                        style="primary",
                    ),
                )
            ),
        )
        return _apply_env_tag(
            DiscordMessage(
                embeds=(embed,),
                components=rows,
                ephemeral=True,
                suppress_mentions=True,
            ),
            env_tag,
        )

    if result.mode == "mine":
        lines: list[str] = []
        for item in result.my_vms:
            vm = item.vm
            disk_text = _format_vm_disk_short(item.disk)
            disk_suffix = f"  {disk_text}" if disk_text else ""
            if vm.state == "running":
                rem = _format_remaining(vm.expires_at, result.collected_at)
                gpu_text = _format_vm_gpu_short(item)
                lines.append(
                    f"▶️ `{vm.name}` [running] `{vm.ip}` ({vm.node} / {_vm_flavor_label(vm)})  "
                    f"{rem}  {gpu_text}{disk_suffix}"
                )
            elif vm.state == "stopped":
                lines.append(
                    f"⏸️ `{vm.name}` [stopped] `{vm.ip}` ({vm.node} / {_vm_flavor_label(vm)})  "
                    f"停止中（再開: `/start {vm.name}`）{disk_suffix}"
                )
            elif vm.state == "create_queued":
                pos = item.queue_position or "?"
                loc = (
                    f"{vm.requested_node} 指定 / {_vm_flavor_label(vm)}"
                    if vm.requested_node
                    else _vm_flavor_label(vm)
                )
                lines.append(
                    f"⏳ `{vm.name}` [create_queued] `{vm.ip}` ({loc})  予約 {pos}番目"
                )
            else:
                pos = item.queue_position or "?"
                lines.append(
                    f"⏳ `{vm.name}` [start_queued] `{vm.ip}` ({vm.node} / {_vm_flavor_label(vm)})  "
                    f"予約 {pos}番目{disk_suffix}"
                )
        if lines:
            running_c = sum(1 for item in result.my_vms if item.vm.state == "running")
            stopped_c = sum(1 for item in result.my_vms if item.vm.state == "stopped")
            queued_c = sum(
                1
                for item in result.my_vms
                if item.vm.state in {"create_queued", "start_queued"}
            )
            summary = f"合計: 稼働 {running_c} / 停止 {stopped_c} / 予約 {queued_c}"
            has_disk = (
                any(item.disk is not None for item in result.my_vms)
                or result.total_disk_allocated_bytes > 0
            )
            if has_disk:
                has_used = (
                    any(
                        item.disk is not None and item.disk.used_bytes is not None
                        for item in result.my_vms
                    )
                    or result.total_disk_used_bytes > 0
                )
                alloc_str = _format_gb(result.total_disk_allocated_bytes, decimals=0)
                if has_used:
                    used_str = _format_gb(result.total_disk_used_bytes)
                    summary += f" | ディスク実使用 {used_str} / 割当 {alloc_str}"
                else:
                    summary += f" | ディスク割当 {alloc_str}"
            lines.append("")
            lines.append(summary)
        body = "\n".join(lines) if lines else "保有している VM はありません。"
        embed = EmbedSpec(
            title=f"あなたの VM（{len(result.my_vms)} / 上限 {result.vm_limit} 台）",
            description=body,
            color=_COLOR_INFO,
            footer=f"取得: {_format_collected_time(result.collected_at)}",
        )
        rows = (
            ActionRowSpec(
                components=(
                    ButtonSpec(
                        label="更新",
                        custom_id="status:refresh:mine:0",
                        style="primary",
                    ),
                )
            ),
        )
        return _apply_env_tag(
            DiscordMessage(
                embeds=(embed,),
                components=rows,
                ephemeral=True,
                suppress_mentions=True,
            ),
            env_tag,
        )

    if result.mode == "users":
        lines = [
            f"全体合計: {result.total_vm_count} 台"
            f"（稼働 {result.total_running_count} / 停止 {result.total_stopped_count} / 予約 {result.total_queued_count}）"
        ]
        if result.total_disk_allocated_bytes > 0 or result.total_disk_used_bytes > 0:
            has_any_used = result.total_disk_used_bytes > 0 or any(
                vm_item.disk is not None and vm_item.disk.used_bytes is not None
                for summary in result.user_summaries
                for vm_item in summary.vms
            )
            alloc_total_str = _format_gb(result.total_disk_allocated_bytes, decimals=0)
            if has_any_used:
                lines.append(
                    f"VM ディスク合計: 実使用 {_format_gb(result.total_disk_used_bytes)}"
                    f" / 割当 {alloc_total_str}"
                )
            else:
                lines.append(f"VM ディスク合計: 割当 {alloc_total_str}")
        if result.cluster_storage_pools:
            pools_by_node: dict[str, list[str]] = {}
            for pool_m in result.cluster_storage_pools:
                pct = (
                    (pool_m.used_bytes / pool_m.total_bytes * 100.0)
                    if pool_m.total_bytes > 0
                    else 0.0
                )
                pools_by_node.setdefault(pool_m.node, []).append(
                    f"{pool_m.pool} {_format_gb(pool_m.used_bytes)}/"
                    f"{_format_gb(pool_m.total_bytes, decimals=0)} ({pct:.0f}%)"
                )
            pool_parts = [
                f"{n} [{', '.join(items)}]" for n, items in pools_by_node.items()
            ]
            lines.append(f"プール使用量: {' / '.join(pool_parts)}")

        if result.user_summaries:
            lines.append("")
            current_len = sum(len(ln) + 1 for ln in lines)
            for summary in result.user_summaries:
                if summary.disk_known_count > 0:
                    has_used = (
                        any(
                            v.disk is not None and v.disk.used_bytes is not None
                            for v in summary.vms
                        )
                        or summary.total_disk_used_bytes > 0
                    )
                    alloc_str = _format_gb(
                        summary.total_disk_allocated_bytes, decimals=0
                    )
                    if has_used:
                        disk_hdr = (
                            f" | 実使用 {_format_gb(summary.total_disk_used_bytes)}"
                            f" / 割当 {alloc_str}"
                        )
                    else:
                        disk_hdr = f" | 割当 {alloc_str}"
                else:
                    disk_hdr = ""
                user_line = (
                    f"**@{summary.username}** — {len(summary.vms)}/{summary.vm_limit}台 "
                    f"(稼働{summary.running_count}/停止{summary.stopped_count}/予約{summary.queued_count})"
                    f"{disk_hdr}"
                )
                if current_len + len(user_line) + 1 > _EMBED_DESC_SOFT_LIMIT:
                    lines.append("…（表示上限に達したため一部省略）")
                    break
                lines.append(user_line)
                current_len += len(user_line) + 1

                for vm_item in summary.vms:
                    vm = vm_item.vm
                    fl_label = _vm_flavor_label(vm)
                    if vm.node:
                        loc = f"{vm.node} / {fl_label}"
                    elif vm.requested_node:
                        loc = f"{vm.requested_node} 指定 / {fl_label}"
                    else:
                        loc = fl_label
                    disk_c = _format_vm_disk_compact(vm_item.disk)
                    disk_part = f" — {disk_c}" if disk_c else ""
                    vm_line = f"  • `{vm.name}` [{vm.state}] {loc}{disk_part}"
                    if current_len + len(vm_line) + 1 > _EMBED_DESC_SOFT_LIMIT:
                        lines.append("  • …")
                        current_len += 6
                        break
                    lines.append(vm_line)
                    current_len += len(vm_line) + 1
        else:
            lines.append("")
            lines.append("登録されている利用者はいません。")

        page_suffix = (
            f" ({result.page + 1}/{result.total_pages})"
            if result.total_pages > 1
            else ""
        )
        embed = EmbedSpec(
            title=f"全ユーザー VM・ディスク使用状況{page_suffix}",
            description="\n".join(lines),
            color=_COLOR_INFO,
            footer=f"取得: {_format_collected_time(result.collected_at)}",
        )
        user_buttons: list[ButtonSpec] = [
            ButtonSpec(
                label="更新",
                custom_id=f"status:refresh:users:{result.page}",
                style="primary",
            )
        ]
        if result.total_pages > 1:
            user_buttons.append(
                ButtonSpec(
                    label="前へ",
                    custom_id=f"status:page:users:{max(0, result.page - 1)}",
                    style="secondary",
                    disabled=result.page <= 0,
                )
            )
            user_buttons.append(
                ButtonSpec(
                    label="次へ",
                    custom_id=f"status:page:users:{min(result.total_pages - 1, result.page + 1)}",
                    style="secondary",
                    disabled=result.page >= result.total_pages - 1,
                )
            )
        return _apply_env_tag(
            DiscordMessage(
                embeds=(embed,),
                components=(ActionRowSpec(components=tuple(user_buttons)),),
                ephemeral=True,
                suppress_mentions=True,
            ),
            env_tag,
        )

    lines = [_format_node_status_line(e, result.collected_at) for e in result.entries]
    if lines:
        lines.append("")
        lines.extend(
            _build_cluster_summary_lines(
                result.queue_items,
                result.available_flavors,
                available_flavor_vram_gb=result.available_flavor_vram_gb,
            )
        )
    body = "\n".join(lines) if lines else "稼働中のノードはありません。"
    page_suffix = (
        f" ({result.page + 1}/{result.total_pages})" if result.total_pages > 1 else ""
    )
    embed = EmbedSpec(
        title=f"ML クラスタ稼働状況{page_suffix}",
        description=body,
        color=_COLOR_INFO,
        footer=f"取得: {_format_collected_time(result.collected_at)}",
    )

    buttons: list[ButtonSpec] = [
        ButtonSpec(
            label="更新",
            custom_id=f"status:refresh:all:{result.page}",
            style="primary",
        )
    ]
    if result.total_pages > 1:
        buttons.append(
            ButtonSpec(
                label="前へ",
                custom_id=f"status:page:all:{max(0, result.page - 1)}",
                style="secondary",
                disabled=result.page <= 0,
            )
        )
        buttons.append(
            ButtonSpec(
                label="次へ",
                custom_id=f"status:page:all:{min(result.total_pages - 1, result.page + 1)}",
                style="secondary",
                disabled=result.page >= result.total_pages - 1,
            )
        )

    action_rows: list[ActionRowSpec] = [ActionRowSpec(components=tuple(buttons))]
    if result.entries:
        options = tuple(
            SelectOptionSpec(
                label=entry.node.name,
                value=entry.node.name,
                description=_format_node_select_description(entry),
            )
            for entry in result.entries[:25]
        )
        action_rows.append(
            ActionRowSpec(
                components=(
                    SelectMenuSpec(
                        custom_id="status:select",
                        placeholder="詳細を見るノードを選択",
                        options=options,
                    ),
                )
            )
        )

    return _apply_env_tag(
        DiscordMessage(
            embeds=(embed,),
            components=tuple(action_rows),
            ephemeral=True,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_status_detail(
    result: StatusDetailResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral ``/status <node>`` detailed embed."""
    n = result.node
    metrics = result.metrics
    icon = VISUAL_STATUS_ICON[result.visual_status]
    status_label = _VISUAL_STATUS_LABEL[result.visual_status]
    fields: list[EmbedFieldSpec] = []

    if n.inventory is not None and n.inventory.gpus:
        assigned_map: dict[str, str] = {}
        for vm_entry in result.running_vms:
            owner = vm_entry.owner_username or "unknown"
            for gid in vm_entry.vm.assigned_gpus or ():
                assigned_map[gid] = f"@{owner} (`{vm_entry.vm.name}`)"
        gpu_lines: list[str] = []
        for gpu in n.inventory.gpus:
            holder = assigned_map.get(gpu.gpu_id, "空き")
            gpu_lines.append(
                f"`{gpu.gpu_id}` ({gpu.gpu_type} / {gpu.vram_gb}GB / `{gpu.pci_address}`): {holder}"
            )
        fields.append(EmbedFieldSpec(name="GPU 割り当て", value="\n".join(gpu_lines)))

    if result.max_vcpus > 0 or result.max_ram_gb > 0:
        compute_value = (
            f"vCPU: {result.used_vcpus} / {result.total_vcpus}"
            f"（空き {result.free_vcpus}・1VM上限 {result.max_vcpus}）\n"
            f"RAM: {result.used_ram_gb} / {result.total_ram_gb} GB"
            f"（空き {result.free_ram_gb} GB・1VM上限 {result.max_ram_gb} GB）"
        )
    else:
        compute_value = (
            f"vCPU: {result.used_vcpus} / {result.total_vcpus}\n"
            f"RAM: {result.used_ram_gb} / {result.total_ram_gb} GB"
        )
    fields.append(
        EmbedFieldSpec(
            name="計算リソース予約状況",
            value=compute_value,
            inline=True,
        )
    )

    if metrics is not None:
        mem_used_gb = metrics.mem_used_bytes / (1024**3)
        mem_total_gb = metrics.mem_total_bytes / (1024**3)
        storage_lines = [
            f"`{sp.pool}`: {sp.used_bytes / (1024**3):.0f}/{sp.total_bytes / (1024**3):.0f}GB"
            for sp in metrics.storage_pools
        ]
        fields.append(
            EmbedFieldSpec(
                name="ホスト実測 / ストレージ",
                value=(
                    f"load1: {metrics.load1:.2f} / {metrics.cpu_cores} cores\n"
                    f"RAM: {mem_used_gb:.1f} / {mem_total_gb:.1f} GB\n"
                    + (
                        "\n".join(storage_lines)
                        if storage_lines
                        else "ストレージ情報なし"
                    )
                ),
                inline=True,
            )
        )

    vm_summary_lines = [
        f"稼働中: {len(result.running_vms)} 台",
        f"停止中: {len(result.stopped_vms)} 台",
        f"起動予約待ち: {len(result.start_queued_vms)} 台",
    ]
    for vm_entry in result.running_vms:
        rem = _format_remaining(vm_entry.vm.expires_at, result.collected_at)
        vm_summary_lines.append(
            f"- ▶️ `{vm_entry.vm.name}` (@{vm_entry.owner_username or '?'}, {_vm_flavor_label(vm_entry.vm)}, {rem})"
        )
    fields.append(
        EmbedFieldSpec(name="ノード上の VM", value="\n".join(vm_summary_lines))
    )

    allow_str = (
        ", ".join(
            _format_flavor_with_vram(fname, result.allow_flavor_vram_gb)
            for fname in n.allow_flavors
        )
        if n.allow_flavors
        else "制限なし"
    )
    cpu_raw = n.inventory.cpu_model if n.inventory is not None else None
    cpu_override = n.cpu_label.strip() if n.cpu_label and n.cpu_label.strip() else None
    if cpu_override and cpu_raw and cpu_override != cpu_raw:
        cpu_detail_line = f"CPU: `{cpu_override}` (`{cpu_raw}`)\n"
    elif cpu_raw:
        cpu_detail_line = f"CPU: `{cpu_raw}`\n"
    elif cpu_override:
        cpu_detail_line = f"CPU: `{cpu_override}`\n"
    else:
        cpu_detail_line = ""

    fields.append(
        EmbedFieldSpec(
            name="ノード情報",
            value=(
                f"{cpu_detail_line}"
                f"管理 IP: `{n.ip}`\n許可 Flavor: `{allow_str}`\n状態: `{n.state}`"
            ),
        )
    )

    embed = EmbedSpec(
        title=f"{icon} {n.name}（{status_label}）",
        color=_COLOR_INFO,
        fields=tuple(fields),
        footer=f"取得: {_format_collected_time(result.collected_at)}",
    )
    row = ActionRowSpec(
        components=(
            ButtonSpec(
                label="更新",
                custom_id=f"status:detail:{n.name}",
                style="primary",
            ),
        )
    )
    return _apply_env_tag(
        DiscordMessage(
            embeds=(embed,),
            components=(row,),
            ephemeral=True,
            suppress_mentions=True,
        ),
        env_tag,
    )


# ---------------------------------------------------------------------------
# Users & Keys
# ---------------------------------------------------------------------------


def render_register_reply(
    result: RegisterResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/register``."""
    if result.is_update:
        msg = (
            f"登録情報を更新しました（ユーザー名: `{result.user.username}`, "
            f"Tailscale: `{result.user.ts_email}`）。"
        )
        if result.ts_email_changed:
            if result.ts_already_member:
                msg += (
                    "\n新しい Tailscale アカウントはすでに ML 専用 Tailnet に参加済みのため、"
                    "ACL を更新しました。"
                )
            elif result.ts_manual_invite_required:
                msg += (
                    "\nACL を更新しました（Tailscale への自動招待が利用できないため、"
                    "管理者による手動招待をお待ちください）。"
                )
            else:
                msg += "\n新しいメールアドレスへ Tailnet 招待を再送し、ACL を更新しました。"
    else:
        if result.ts_already_member:
            ts_line = (
                f"Tailscale アカウント（`{result.user.ts_email}`）は"
                "すでに ML 専用 Tailnet に参加済みです。"
            )
        elif result.ts_manual_invite_required:
            ts_line = (
                "Tailscale への自動招待が利用できないため、管理者が Tailscale 管理画面から"
                "招待（メールまたは招待リンク）を共有するまでお待ちください。"
            )
        else:
            ts_line = (
                "Tailnet 招待メールを確認して ML 専用 Tailnet に参加してください。"
            )

        lines = [
            f"利用者登録が完了しました（ユーザー名: `{result.user.username}`, "
            f"UID: `{result.user.uid}`, Tailscale: `{result.user.ts_email}`）。",
            ts_line,
        ]
        for kr in result.key_results:
            if kr.ok:
                label = kr.comment or kr.fingerprint or "key"
                lines.append(
                    f"- {kr.line_number}行目: 登録成功 (`{label}` / `{kr.fingerprint}`)"
                )
            else:
                lines.append(f"- {kr.line_number}行目: 登録失敗 ({kr.error})")
        msg = "\n".join(lines)

    if not result.dm_ok:
        msg += (
            "\n\n⚠️ **注意**: テスト用の DM を送信できませんでした。"
            "サーバーのメンバーからのダイレクトメッセージを受け取れる設定にしてください。"
        )
    return _apply_env_tag(DiscordMessage(content=msg, ephemeral=True), env_tag)


def render_admin_user_registered(
    user: User,
    *,
    manual_invite_required: bool = False,
    is_email_update: bool = False,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` audit message for registration or Tailscale account update."""
    prefix = "📧 Tailscale アカウント変更" if is_email_update else "🆕 新規利用者登録"
    content = (
        f"{prefix}: `{user.username}` (<@{user.discord_id}>, "
        f"UID: `{user.uid}`, Tailscale: `{user.ts_email}`)"
    )
    if manual_invite_required:
        if is_tailscale_idp_login(user.ts_email):
            content += (
                f"\n⚠️ 非メール形式の Tailscale アカウント（`{user.ts_email}`）のため自動招待できません。"
                "Tailscale 管理画面の **Users → Invite external users** で招待リンクを発行し、"
                "本人に共有してください。"
            )
        else:
            content += (
                "\n⚠️ Tailscale 自動招待が利用できません。Tailscale 管理画面の "
                f"**Users → Invite external users** から `{user.ts_email}` を手動招待してください。"
            )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_delete_user_reply(
    result: DeleteUserResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/delete``."""
    lines = [
        f"利用者 `{result.user.username}` の削除予定を登録しました"
        f"（実行予定: {_format_dt(result.delete_at)}）。"
    ]
    if result.stopped_vms:
        lines.append(
            f"- 即時停止した VM: {', '.join(f'`{v}`' for v in result.stopped_vms)}"
        )
    if result.cancelled_queues:
        lines.append(
            f"- 取り消した予約: {', '.join(f'`{v}`' for v in result.cancelled_queues)}"
        )
    lines.append(f"- SMB アカウント無効化: {'完了' if result.smb_disabled else '失敗'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_admin_delete_scheduled(
    user: User,
    delete_at: datetime,
    *,
    stopped_vms: Sequence[str] = (),
    cancelled_queues: Sequence[str] = (),
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` notice for scheduled deletion."""
    lines = [
        f"🗑️ 削除予定を登録しました: `{user.username}` (<@{user.discord_id}>)",
        f"削除実行予定日時: {_format_dt(delete_at)}",
    ]
    if stopped_vms:
        lines.append(f"即時停止 VM: {', '.join(f'`{v}`' for v in stopped_vms)}")
    if cancelled_queues:
        lines.append(f"取消予約: {', '.join(f'`{v}`' for v in cancelled_queues)}")
    lines.append(f"元に戻すには `/restore {user.username}` を実行してください。")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_restore_user_reply(
    result: RestoreUserResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/restore``."""
    smb_text = "有効化完了" if result.smb_enabled else "失敗"
    content = (
        f"利用者 `{result.user.username}` を復元しました（SMB 再有効化: {smb_text}）。\n"
        "停止されていた VM は `/start <vm>` で再開できます。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_admin_user_restored(user: User, *, env_tag: str = "") -> DiscordMessage:
    """Render ``#admin`` audit message for user restore."""
    content = f"♻️ 利用者を復元しました: `{user.username}` (<@{user.discord_id}>)"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_user_purged(
    summary: PurgedUserSummary, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` report when due deletion executes."""
    lines = [f"🧹 利用者 `{summary.user.username}` の本削除を実行しました。"]
    lines.append(f"- SMB 個人領域削除: {'完了' if summary.smb_deleted else '失敗'}")
    if summary.destroyed_vms:
        lines.append(
            f"- 破棄した VM: {', '.join(f'`{v}`' for v in summary.destroyed_vms)}"
        )
    for vm_name, err in summary.failed_vms:
        lines.append(f"- `{vm_name}`: 破棄失敗 ({err})")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_add_keys_reply(
    result: AddKeysResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/key add``."""
    lines = [f"SSH 公開鍵の追加結果（追加: {result.added_count} 件）:"]
    for kr in result.key_results:
        if kr.ok:
            label = kr.comment or kr.fingerprint or "key"
            lines.append(
                f"- {kr.line_number}行目: 成功 (`{label}` / `{kr.fingerprint}`)"
            )
        else:
            lines.append(f"- {kr.line_number}行目: 失敗 ({kr.error})")
    if result.vm_results:
        lines.append("VM 反映:")
        for vm_name, ok, err in result.vm_results:
            lines.append(f"- `{vm_name}`: {'反映済み' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_remove_key_reply(
    result: RemoveKeyResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/key remove``."""
    label = result.removed_key.comment or result.removed_key.fingerprint
    lines = [f"公開鍵 `{label}` (`{result.removed_key.fingerprint}`) を削除しました。"]
    for vm_name, ok, err in result.vm_results:
        lines.append(f"- `{vm_name}`: {'反映済み' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_list_keys_reply(
    result: ListKeysResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/key list``."""
    if not result.keys:
        return _apply_env_tag(
            DiscordMessage(
                content="登録されている SSH 公開鍵はありません。", ephemeral=True
            ),
            env_tag,
        )
    lines = [
        f"`{result.user.username}` の登録済み SSH 公開鍵（{len(result.keys)} 本）:"
    ]
    for key in result.keys:
        key_type = key.key.split(" ", 1)[0]
        comment = key.comment or "(コメントなし)"
        lines.append(
            f"- `{comment}` | `{key_type}` | `{key.fingerprint}` | {_format_dt(key.added_at)}"
        )
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


# ---------------------------------------------------------------------------
# VM lifecycle replies
# ---------------------------------------------------------------------------


def render_request_vm_reply(
    result: RequestVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/request``."""
    vm = result.vm
    fl_label = _vm_flavor_label(vm)
    if result.status == "running":
        lines = [
            f"🟢 VM `{vm.name}` を起動しました。",
            f"- ノード / Flavor: `{vm.node}` / `{fl_label}` (`{vm.image}`)",
            f"- 固定 IP: `{vm.ip}`",
            f"- SSH 接続: `ssh {result.user.username}@{vm.ip}`",
            f"- 期限: {_format_dt(vm.expires_at)}",
        ]
    else:
        lines = [
            f"🟡 空き枠がないため予約キューに入りました（順番: {result.queue_position or 1}番目）。",
            f"- VM 名: `{vm.name}` / Flavor: `{fl_label}` (`{vm.image}`)",
        ]
        if vm.requested_node:
            lines.append(f"- 指定ノード: `{vm.requested_node}`")
        lines.extend(
            [
                f"- 確保済み固定 IP: `{vm.ip}`",
                "空き次第自動で作成・起動し、DM でお知らせします。",
            ]
        )

    if result.desktop_error:
        lines.append(f"⚠️ デスクトップ準備エラー: {result.desktop_error}")

    if result.dm_blocked:
        if result.is_first_request and result.user_guide_url:
            lines.append(f"📖 利用ガイド: {result.user_guide_url}")
        if result.desktop_credentials is not None:
            lines.append(
                "🖥️ リモートデスクトップ接続情報（DM 送信不可のためこちらに表示）:"
            )
            lines.append(
                _format_desktop_creds_block(result.desktop_credentials, vm_name=vm.name)
            )
        lines.append(_DM_BLOCKED_WARNING.strip())

    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_shutdown_vm_reply(
    result: ShutdownVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/shutdown``."""
    if result.previous_state == "start_queued":
        content = f"⏸️ `{result.vm.name}` の起動予約を取り消しました（`stopped` 維持）。"
    else:
        content = (
            f"⏸️ `{result.vm.name}` を停止し、GPU を解放しました。\n"
            f"ディスク環境と固定 IP (`{result.vm.ip}`) は保持されています。再開するには `/start {result.vm.name}` を実行してください。"
        )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_start_vm_reply(
    result: StartVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/start``."""
    vm = result.vm
    fl_label = _vm_flavor_label(vm)
    if result.status == "running":
        lines = [
            f"▶️ `{vm.name}` を起動しました。",
            f"- ノード / Flavor: `{vm.node}` / `{fl_label}`",
            f"- 固定 IP: `{vm.ip}`",
            f"- 期限: {_format_dt(vm.expires_at)}",
        ]
        if result.flavor_changed:
            lines.append(
                "※ 指定された Flavor で計算リソース（GPU/vCPU/RAM）を変更して起動しました。"
            )
    else:
        lines = [
            f"🟡 ノード `{vm.node}` の空き枠待ちのため起動予約に入りました（順番: {result.queue_position or 1}番目）。",
            f"- VM 名: `{vm.name}` / Flavor: `{fl_label}`",
            "枠が空き次第自動で起動し、DM でお知らせします。",
        ]

    if result.desktop_error:
        lines.append(f"⚠️ デスクトップ準備エラー: {result.desktop_error}")

    if result.desktop_credentials is not None:
        if result.desktop_credentials.password:
            if result.dm_blocked:
                lines.append(
                    "🖥️ リモートデスクトップ接続情報（DM 送信不可のためこちらに表示）:"
                )
                lines.append(
                    _format_desktop_creds_block(
                        result.desktop_credentials, vm_name=vm.name
                    )
                )
                lines.append(_DM_BLOCKED_WARNING.strip())
        elif result.status == "running":
            lines.append("🖥️ リモートデスクトップ接続情報:")
            lines.append(
                _format_desktop_creds_block(result.desktop_credentials, vm_name=vm.name)
            )

    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_restart_vm_reply(
    result: RestartVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/restart``."""
    vm = result.vm
    lines = [
        f"🔄 `{vm.name}` を再起動しました。",
        f"- ノード / Flavor: `{vm.node}` / `{_vm_flavor_label(vm)}`",
        f"- 固定 IP: `{vm.ip}`",
        f"- 期限（維持）: {_format_dt(vm.expires_at)}",
    ]

    if result.desktop_credentials is not None:
        if result.desktop_credentials.password:
            if result.dm_blocked:
                lines.append(
                    "🖥️ リモートデスクトップ接続情報（DM 送信不可のためこちらに表示）:"
                )
                lines.append(
                    _format_desktop_creds_block(
                        result.desktop_credentials, vm_name=vm.name
                    )
                )
                lines.append(_DM_BLOCKED_WARNING.strip())
        else:
            lines.append("🖥️ リモートデスクトップ接続情報:")
            lines.append(
                _format_desktop_creds_block(result.desktop_credentials, vm_name=vm.name)
            )
    elif result.dm_blocked:
        lines.append(
            "⚠️ 所有者へのデスクトップパスワード DM 送信に失敗しました。"
            f"所有者から `/desktop {vm.name}` を実行するよう案内してください。"
        )

    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_change_vm_reply(
    result: ChangeVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/change``."""
    vm = result.vm
    old_label = format_vm_flavor_spec(
        result.old_flavor, result.old_vcpus, result.old_ram_gb
    )
    new_label = _vm_flavor_label(vm)
    if result.restarted:
        lines = [
            f"🔧 `{vm.name}` の割り当てを変更し、再起動して反映しました。",
            f"- 変更: `{old_label}` → `{new_label}`（実効: {result.effective_vcpus} vCPU / {result.effective_ram_gb} GB RAM）",
            f"- ノード / 固定 IP: `{vm.node}` / `{vm.ip}`",
            f"- 期限（維持）: {_format_dt(vm.expires_at)}",
        ]
    elif vm.state == "running":
        lines = [
            f"🔧 `{vm.name}` の割り当てを変更し、空き枠で自動起動しました。",
            f"- 変更: `{old_label}` → `{new_label}`（実効: {result.effective_vcpus} vCPU / {result.effective_ram_gb} GB RAM）",
            f"- ノード / 固定 IP: `{vm.node}` / `{vm.ip}`",
            f"- 期限: {_format_dt(vm.expires_at)}",
        ]
    elif vm.state == "stopped":
        lines = [
            f"🔧 停止中 VM `{vm.name}` の割り当てを変更しました。",
            f"- 変更: `{old_label}` → `{new_label}`（実効: {result.effective_vcpus} vCPU / {result.effective_ram_gb} GB RAM）",
            f"- 次回 `/start {vm.name}` 時に新しい割り当てで起動します。",
        ]
    else:
        lines = [
            f"🔧 予約中 VM `{vm.name}` の割り当てを変更しました（状態: `{vm.state}`）。",
            f"- 変更: `{old_label}` → `{new_label}`（実効: {result.effective_vcpus} vCPU / {result.effective_ram_gb} GB RAM）",
        ]

    if result.desktop_credentials is not None:
        if result.desktop_credentials.password:
            if result.dm_blocked:
                lines.append(
                    "🖥️ リモートデスクトップ接続情報（DM 送信不可のためこちらに表示）:"
                )
                lines.append(
                    _format_desktop_creds_block(
                        result.desktop_credentials, vm_name=vm.name
                    )
                )
                lines.append(_DM_BLOCKED_WARNING.strip())
        elif result.restarted:
            lines.append("🖥️ リモートデスクトップ接続情報:")
            lines.append(
                _format_desktop_creds_block(result.desktop_credentials, vm_name=vm.name)
            )

    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_extend_vm_reply(
    result: ExtendVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/extend``."""
    content = (
        f"⏰ `{result.vm.name}` の期限を延長しました。\n"
        f"新しい期限: {_format_dt(result.new_expires_at)}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_clone_vm_reply(
    result: CloneVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/clone``."""
    content = (
        f"📋 `{result.source_vm.name}` から `{result.cloned_vm.name}` を複製しました（状態: `stopped`）。\n"
        f"- 新しい固定 IP: `{result.cloned_vm.ip}`\n"
        f"- 起動するには `/start {result.cloned_vm.name}` を実行してください（`~/fast`・`~/hdd` は空の領域として初期化されます）。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_rename_vm_reply(
    result: RenameVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/rename``."""
    content = (
        f"✏️ VM 名を `{result.old_name}` から `{result.new_name}` に変更しました。\n"
        f"- 状態: `{result.vm.state}` / 固定 IP: `{result.vm.ip}`"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_destroy_vm_reply(
    result: DestroyVmResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/destroy``."""
    if result.previous_state == "create_queued":
        content = f"🗑️ 作成予約中だった `{result.vm.name}` を破棄し、固定 IP `{result.ip_released}` を返却しました。"
    else:
        content = (
            f"🗑️ `{result.vm.name}` と全ローカルディスクを完全に破棄し、"
            f"固定 IP `{result.ip_released}` をプールへ返却しました（`~/nas` と `~/datasets` のデータは残ります）。"
        )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_desktop_reply(
    result: DesktopInfoResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/desktop``."""
    if result.dm_blocked:
        content = (
            f"🖥️ `{result.vm.name}` のリモートデスクトップ接続情報を再発行しました:\n"
            f"{_format_desktop_creds_block(result.credentials, vm_name=result.vm.name)}"
            f"{_DM_BLOCKED_WARNING}"
        )
    else:
        content = f"🖥️ `{result.vm.name}` のリモートデスクトップ接続情報を再発行し、DM で送信しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


# ---------------------------------------------------------------------------
# DMs & #general fallback
# ---------------------------------------------------------------------------


def render_user_guide_dm(
    user_guide_url: str | None, *, env_tag: str = ""
) -> DiscordMessage:
    """Render first-request DM containing the user guide URL."""
    guide = user_guide_url or "#general のピン留め案内"
    content = (
        "📖 ML クラスタの初回 VM 利用ありがとうございます！\n"
        f"使い方・ストレージ構成の案内はこちらです: {guide}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_desktop_credentials_dm(
    vm_name: str,
    creds: DesktopCredentials,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM with RDP and Sunshine connection credentials."""
    content = (
        f"🖥️ `{vm_name}` のリモートデスクトップ接続情報:\n"
        f"{_format_desktop_creds_block(creds, vm_name=vm_name)}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_queued_started_dm(
    vm: Vm,
    username: str,
    *,
    desktop_creds: DesktopCredentials | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM sent when a queued VM starts automatically."""
    lines = [
        f"🟢 予約していた VM `{vm.name}` が起動しました！",
        f"- ノード / Flavor: `{vm.node}` / `{_vm_flavor_label(vm)}`",
        f"- 固定 IP: `{vm.ip}`",
        f"- SSH 接続: `ssh {username}@{vm.ip}`",
        f"- 期限: {_format_dt(vm.expires_at)}",
    ]
    if desktop_creds is not None:
        lines.append("🖥️ リモートデスクトップ接続情報:")
        lines.append(_format_desktop_creds_block(desktop_creds, vm_name=vm.name))
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_expiring_dm(
    vm: Vm, *, has_queue: bool = False, env_tag: str = ""
) -> DiscordMessage:
    """Render DM warning owner that VM lease expires soon."""
    content = f"⏳ `{vm.name}` の利用期限が近づいています（期限: {_format_dt(vm.expires_at)}）。"
    if has_queue:
        content += "\n⚠️ 予約待ちがいるため、期限になると自動で `shutdown` されます。"
    else:
        content += f"\n延長するには `/extend {vm.name} <期間>` を実行してください。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_expired_dm(vm: Vm, *, env_tag: str = "") -> DiscordMessage:
    """Render DM notifying owner of automatic expiry ``shutdown``."""
    content = (
        f"⏰ `{vm.name}` の利用期限が切れたため、自動で `shutdown` して GPU を解放しました。\n"
        f"ディスク環境と固定 IP (`{vm.ip}`) は保持されています。再開するには `/start {vm.name}` を実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_poweroff_dm(vm: Vm, *, env_tag: str = "") -> DiscordMessage:
    """Render DM notifying owner after guest ``sudo poweroff`` detection."""
    content = (
        f"⏸️ `{vm.name}` のゲスト OS 停止（`poweroff`）を検知したため、GPU を解放して `stopped` に更新しました。\n"
        f"再開するには `/start {vm.name}` を実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_node_reboot_restarted_dm(vm: Vm, *, env_tag: str = "") -> DiscordMessage:
    """Render DM notifying owner after automatic VM restart following host reboot."""
    content = (
        f"🔄 物理ノード `{vm.node or '-'}` の電源断・再起動を検知したため、"
        f"稼働中だった VM `{vm.name}` を自動で再起動しました。\n"
        f"- 固定 IP: `{vm.ip}` / 期限（維持）: {_format_dt(vm.expires_at)}\n"
        "※ 電源断前に実行していたプロセスは終了しています。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_retire_notice_dm(node_name: str, *, env_tag: str = "") -> DiscordMessage:
    """Render DM notifying VM owner that host node is retiring."""
    content = (
        f"ℹ️ ノード `{node_name}` は取り外し作業に入りました。"
        "必要なデータは `~/nas` に退避し、不要になった VM は `/destroy` してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_retire_queue_cancelled_dm(
    node_name: str, vm_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM notifying a user that a node-pinned ``create_queued`` booking was cancelled."""
    content = (
        f"⚠️ 指定ノード `{node_name}` の取り外しに伴い、"
        f"予約待ちの VM `{vm_name}` を取り消しました。"
        "必要な場合は別のノードで再度 `/request` を実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_dm_blocked_fallback(discord_id: str, *, env_tag: str = "") -> DiscordMessage:
    """Render ``#general`` fallback reminder without any IP, password, or secrets."""
    content = (
        f"<@{discord_id}> DM を受け取れる設定にしてください"
        "（`/status mine` で現在の VM 状態を確認できます）"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


# ---------------------------------------------------------------------------
# #activity (always suppress_mentions=True)
# ---------------------------------------------------------------------------


def render_activity_vm_started(
    vm: Vm, username: str, flavor: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM start or creation."""
    content = (
        f"🔴 `{vm.node}`: @{username} が `{vm.name}` (`{flavor}`) を起動しました"
        f"（期限: {_format_dt(vm.expires_at)}）"
    )
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_queued(
    vm: Vm, username: str, flavor: str, position: int, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for queued VM booking."""
    target = (
        f"`{vm.node}`"
        if vm.node
        else (f"`{vm.requested_node}`" if vm.requested_node else "クラスタ")
    )
    content = (
        f"🟡 {target}: @{username} が `{vm.name}` (`{flavor}`) を予約しました"
        f"（順番: {position}番目）"
    )
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_stopped(
    vm_name: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM shutdown."""
    content = f"🟢 @{username} の `{vm_name}` が停止し、GPU が解放されました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_restarted(
    vm: Vm, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM restart."""
    content = f"🔄 @{username} が `{vm.name}` (`{vm.node}`) を再起動しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_changed(
    vm: Vm,
    username: str,
    old_spec: str,
    new_spec: str,
    *,
    restarted: bool,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#activity`` message for VM resource / flavor change."""
    if vm.node:
        target = f"`{vm.node}`"
    elif vm.requested_node:
        target = f"予約 (`{vm.requested_node}`)"
    else:
        target = "予約"
    suffix = "（再起動して反映）" if restarted else ""
    content = (
        f"🔧 {target}: @{username} が `{vm.name}` の割り当てを変更しました: "
        f"`{old_spec}` → `{new_spec}`{suffix}"
    )
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_extended(
    vm_name: str, username: str, expires_at: datetime, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM lease extension."""
    content = f"⏰ @{username} が `{vm_name}` の期限を延長しました（新期限: {_format_dt(expires_at)}）"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_destroyed(
    vm_name: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM destruction releasing GPU/resources."""
    content = f"🗑️ @{username} の `{vm_name}` が破棄され、枠が解放されました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_expired(
    vm_name: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for VM expiry auto-shutdown."""
    content = f"⏰ @{username} の `{vm_name}` が期限切れにより自動停止しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_poweroff(
    vm_name: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for guest ``sudo poweroff``."""
    content = f"⏸️ @{username} の `{vm_name}` がゲスト内 `poweroff` により停止しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vm_auto_restarted(
    vm: Vm, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for automatic VM restart after node reboot."""
    content = (
        f"🔄 `{vm.node or '-'}`: ノード再起動後に @{username} の "
        f"`{vm.name}` (`{_vm_flavor_label(vm)}`) を自動再起動しました"
    )
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_maintenance(
    node_name: str, enabled: bool, actor_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message for maintenance mode transition."""
    state = "開始" if enabled else "終了"
    content = f"🔧 `{node_name}`: @{actor_name} がメンテナンスを{state}しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_node_reboot(
    node_name: str,
    actor_name: str,
    running_vms: Sequence[str] = (),
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#activity`` message when an admin requests a physical node reboot."""
    vms_note = (
        f"（稼働中 VM: {', '.join(f'`{name}`' for name in running_vms)}）"
        if running_vms
        else ""
    )
    content = (
        f"🔄 `{node_name}`: @{actor_name} が物理ノードの再起動を実行しました{vms_note}"
    )
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_node_published(
    node_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message when a new node becomes active."""
    content = f"🚀 新しいノード `{node_name}` が公開され、利用可能になりました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_vms_stopped_for_delete(
    username: str, vm_names: Sequence[str], *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#activity`` message when user deletion stops running VMs."""
    vms_text = ", ".join(f"`{v}`" for v in vm_names)
    content = f"🟢 利用者削除予定に伴い @{username} の VM ({vms_text}) を停止しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


# ---------------------------------------------------------------------------
# #admin, #alerts, Config, Nodes, Confirmation & Errors
# ---------------------------------------------------------------------------


def render_admin_vm_stopped_by_admin(
    vm_name: str, owner_username: str, admin_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` audit message when admin stops another user's VM."""
    content = f"🛡️ 管理者 `{admin_name}` が `{owner_username}` の VM `{vm_name}` を停止しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_vm_restarted_by_admin(
    vm_name: str, owner_username: str, admin_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` audit message when admin restarts another user's VM."""
    content = f"🛡️ 管理者 `{admin_name}` が `{owner_username}` の VM `{vm_name}` を再起動しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_vm_destroyed_by_admin(
    vm_name: str, owner_username: str, admin_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` audit message when admin destroys another user's VM."""
    content = f"🛡️ 管理者 `{admin_name}` が `{owner_username}` の VM `{vm_name}` を破棄しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_vm_missing(vm: Vm, *, env_tag: str = "") -> DiscordMessage:
    """Render ``#admin`` alert when a running VM disappears from Proxmox."""
    content = (
        f"🚨 VM `{vm.name}` (`{vm.node}` / VMID `{vm.vmid}`) が Proxmox 上で見つかりません（`missing`）。"
        "状態を `stopped` に戻し、Tailscale ACL を閉じました。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_vm_auto_restart_failed(
    vm: Vm, owner_username: str, error: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#alerts`` warning when automatic post-reboot VM restart fails."""
    safe_err = _sanitize_guest_text(error, max_len=300)
    content = (
        f"⚠️ ノード `{vm.node or '-'}` 再起動後の VM `{vm.name}` "
        f"(owner: `@{owner_username}`) の自動再起動に失敗しました。\n"
        f"- 理由: {safe_err}\n"
        "- 次回の定期処理で再試行します。"
    )
    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert(content),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_admin_queue_dispatch_failed(
    vm: Vm, error: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` alert when dispatching a queued VM fails."""
    content = f"🚨 予約 VM `{vm.name}` (`{vm.flavor}`) の自動起動に失敗しロールバックしました: {error}"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_pve_install_served(
    node: Node, mac: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` notice when ``answer.toml`` is served to a node."""
    content = (
        f"💿 Proxmox 自動インストール応答 (`200`) を送信しました: "
        f"`{node.name}` (`{node.ip}`, MAC: `{mac}`, ディスク: `{node.install_disk}`)"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_pve_install_locked(
    node: Node, mac: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` notice when a locked node requests ``/pve-install``."""
    content = f"🔒 ロック済みノード `{node.name}` (MAC: `{mac}`) からの再インストール要求を `403` で拒否しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_unknown_pve_install(
    probe: PveInstallProbe, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` notice with MAC/DMI/disks for unknown installer POST."""
    macs_str = ", ".join(f"`{m}`" for m in probe.macs) or "(なし)"
    dmi_str = (
        " / ".join(p for p in (probe.dmi_manufacturer, probe.dmi_product) if p)
        or "不明"
    )
    disk_lines: list[str] = []
    for d in probe.disks:
        size_str = (
            f"{d.size_bytes / (1024**3):.0f}GB" if d.size_bytes is not None else "不明"
        )
        model_str = d.model or "不明"
        disk_lines.append(f"- `{d.devpath}` ({model_str}, {size_str})")
    disks_block = "\n".join(disk_lines) if disk_lines else "- (ディスク情報なし)"
    content = (
        "⚠️ 未登録マシンから Proxmox 自動インストール `POST` を検出しました（`404` で待機停止）:\n"
        f"- MAC: {macs_str}\n"
        f"- DMI: {dmi_str}\n"
        f"- 接続ディスク:\n{disks_block}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_pve_rescue_report(
    report: PveRescueReport, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` notice when a rescue SSH live ISO finishes booting."""
    ssh_ips: list[str] = []
    for ip in report.ipv4_addresses:
        if ip and ip not in ssh_ips:
            ssh_ips.append(ip)
    for nic in report.nics:
        if nic.ipv4 and nic.ipv4 not in ssh_ips:
            ssh_ips.append(nic.ipv4)

    ssh_str = (
        " / ".join(f"`ssh root@{ip}`" for ip in ssh_ips) if ssh_ips else "(IPv4 未取得)"
    )
    dmi_str = (
        " / ".join(
            _sanitize_guest_text(p, max_len=80)
            for p in (report.dmi_manufacturer, report.dmi_product)
            if p
        )
        or "不明"
    )

    nic_lines: list[str] = []
    for nic in report.nics:
        parts = [f"`{nic.name}`"]
        if nic.mac:
            parts.append(f"MAC `{nic.mac}`")
        if nic.ipv4:
            parts.append(f"IP `{nic.ipv4}`")
        if nic.link_up is True:
            parts.append("UP")
        elif nic.link_up is False:
            parts.append("DOWN")
        nic_lines.append("- " + " / ".join(parts))

    disk_lines: list[str] = []
    for d in report.disks:
        primary_path = d.by_id_paths[0] if d.by_id_paths else d.devpath
        size_str = (
            f"{d.size_bytes / (1024**3):.0f}GB" if d.size_bytes is not None else "不明"
        )
        model_str = _sanitize_guest_text(d.model, max_len=80) if d.model else "不明"
        flags: list[str] = []
        if d.fstypes:
            flags.append("FS: " + ",".join(d.fstypes))
        if d.has_partitions:
            flags.append("partあり")
        state_str = f" [{', '.join(flags)}]" if flags else " [空]"
        dev_note = f" ({d.devpath})" if primary_path != d.devpath else ""
        disk_lines.append(
            f"- `{primary_path}`{dev_note} — {model_str}, {size_str}{state_str}"
        )

    gpu_lines: list[str] = []
    for gpu in report.gpus:
        iommu_str = f" (IOMMU {gpu.iommu_group})" if gpu.iommu_group is not None else ""
        safe_desc = _sanitize_guest_text(gpu.description, max_len=120)
        gpu_lines.append(f"- `{gpu.pci_address}` {safe_desc}{iommu_str}")

    lines = [
        "🛠️ レスキュー SSH 環境が起動しました（管理用公開鍵で接続可能）:",
        f"- SSH: {ssh_str}",
        f"- DMI: {dmi_str}",
        "- NIC:",
        *(nic_lines or ["- (検出なし)"]),
        "- ディスク（`machines.yaml` 用 `by-id` パス）:",
        *(disk_lines or ["- (検出なし)"]),
    ]
    if gpu_lines:
        lines.append("- GPU / Display:")
        lines.extend(gpu_lines)

    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert("\n".join(lines)),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_admin_extra_pool_wiped(
    result: WipeExtraPoolResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` audit notice after wiping an unmounted extra pool disk."""
    content = (
        f"🧹 ノード `{result.node.name}` の追加プール `{result.pool}` 用ディスクを初期化しました: "
        f"`{result.device}` (`{result.resolved_device}`)"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_node_sync_admin(
    result: SyncMachinesResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` summary for ``machines.yaml`` & alerts sync."""
    if result.error:
        content = f"🚨 git 同期に失敗しました: {result.error}"
        return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)
    lines = ["🔄 `machines.yaml` 同期結果:"]
    if result.added:
        lines.append(f"- 新規ノード登録: {', '.join(result.added)}")
    if result.updated:
        lines.append(f"- 定義更新: {', '.join(result.updated)}")
    if result.retiring:
        lines.append(f"- 取り外し開始: {', '.join(result.retiring)}")
    if result.alerts_synced:
        lines.append("- Prometheus アラートルールを同期しました")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_onboard_result(
    result: OnboardNodeResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` onboarding completion/failure message."""
    steps_str = (
        " → ".join(result.completed_steps) if result.completed_steps else "開始前"
    )
    if result.error:
        content = (
            f"❌ ノード `{result.node.name}` の受け入れが手順 `{result.failed_step}` で失敗しました: "
            f"{result.error}\n完了済み: {steps_str}"
        )
    else:
        content = (
            f"✅ ノード `{result.node.name}` の受け入れが完了し公開されました。\n"
            f"完了手順: {steps_str}"
        )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_retire_completed(
    result_or_name: RetireNodeResult | str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` message when node retirement completes."""
    node_name = (
        result_or_name.node.name
        if isinstance(result_or_name, RetireNodeResult)
        else result_or_name
    )
    content = f"🏁 ノード `{node_name}` の取り外し処理が完了し `retired` になりました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_maintenance_reply(
    result: MaintenanceResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/maintenance``."""
    state_label = "開始" if result.maintenance else "終了"
    content = f"🔧 ノード `{result.node.name}` のメンテナンスを{state_label}しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_admin_maintenance(
    node_name: str, enabled: bool, actor_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` audit message for ``/maintenance``."""
    state_label = "開始" if enabled else "終了"
    content = f"🔧 管理者 `{actor_name}` がノード `{node_name}` のメンテナンスを{state_label}しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_reboot_node_reply(
    result: RebootNodeResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/reboot``."""
    lines = [f"🔄 物理ノード `{result.node.name}` の再起動を要求しました。"]
    if result.running_vms:
        vms_text = ", ".join(f"`{name}`" for name in result.running_vms)
        lines.append(f"- 稼働中 VM: {vms_text}")
        if result.node.maintenance:
            lines.append(
                "- 現在メンテナンス中のため、ノード復旧後の VM 自動再起動はメンテナンス解除まで保留されます。"
            )
        else:
            lines.append(
                "- ノード復旧後、稼働中だった VM は 1 分周期の定期処理で自動再起動されます。"
            )
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_admin_node_reboot(
    node_name: str,
    actor_name: str,
    running_vms: Sequence[str] = (),
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` audit message for ``/reboot``."""
    vms_note = (
        f"（稼働中 VM: {', '.join(f'`{name}`' for name in running_vms)}）"
        if running_vms
        else ""
    )
    content = f"🔄 管理者 `{actor_name}` が物理ノード `{node_name}` の再起動を要求しました{vms_note}。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_node_rebooting_dm(
    node_name: str,
    vm_names: Sequence[str],
    *,
    maintenance: bool = False,
    env_tag: str = "",
) -> DiscordMessage:
    """Render owner DM notifying that their running VM's host node is rebooting."""
    vms_text = ", ".join(f"`{name}`" for name in vm_names)
    recovery_note = (
        "ノードはメンテナンス中のため、メンテナンス解除後に自動再起動されます。"
        if maintenance
        else "ノード復旧後、GPU 割り当てと利用期限を保持したまま自動再起動されます。"
    )
    content = (
        f"🔄 管理者により物理ノード `{node_name}` の再起動が開始されました。\n"
        f"- 対象 VM: {vms_text}\n"
        f"- 実行中だったプロセスは終了します。{recovery_note}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_config_list_reply(
    result: ConfigListResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/config list``."""
    header = f"設定一覧（スコープ: `{result.scope or '*'}`）:"
    lines = [header]
    for item in result.items:
        updater = (
            f", 更新者: {item.updated_by_username}" if item.updated_by_username else ""
        )
        lines.append(
            f"- `{item.key}` = `{item.value}` "
            f"(既定: `{item.default_value}`, 元: `{item.source_scope}`{updater})"
        )
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_config_set_reply(
    result: ConfigSetResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/config set``."""
    content = (
        f"設定 `{result.key}`（スコープ: `{result.scope}`）を "
        f"`{result.old_value}` → `{result.new_value}` に変更しました。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_config_reset_reply(
    result: ConfigResetResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/config reset``."""
    content = (
        f"設定 `{result.key}`（スコープ: `{result.scope}`）の上書きを解除しました"
        f"（有効値: `{result.effective_value}`）。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_admin_config_changed(
    key: str,
    scope: str,
    old_val: str,
    new_val: str,
    actor_name: str,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` audit post for ``/config`` mutation."""
    content = (
        f"⚙️ 設定変更 by `{actor_name}`: `{key}` (`{scope}`) `{old_val}` → `{new_val}`"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_backup_failed_alert(
    result: BackupResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#alerts`` message when restic backup fails."""
    parts: list[str] = []
    if not result.local_ok:
        parts.append(f"ローカル NAS: {result.local_error or '失敗'}")
    if not result.remote_ok:
        parts.append(f"遠隔 SFTP: {result.remote_error or '失敗'}")
    content = f"🚨 `ml-gate` バックアップ失敗: {' / '.join(parts)}"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


_MAX_ALERT_MESSAGE_LEN = 1800


def _format_watts(val: float | None) -> str:
    if val is None:
        return "不明"
    return f"{int(round(val))}W" if abs(val - round(val)) < 0.05 else f"{val:.1f}W"


def _sanitize_guest_text(raw: str, *, max_len: int = 120) -> str:
    cleaned = " ".join(raw.replace("`", "'").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3] + "..."


def _truncate_alert(content: str, max_len: int = _MAX_ALERT_MESSAGE_LEN) -> str:
    if len(content) <= max_len:
        return content
    return content[: max_len - 3] + "..."


def render_gpu_power_limit_reset_alert(
    vm: Vm,
    owner_username: str,
    result: GpuPowerLimitCheckResult,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#alerts`` warning when a VM's GPU power limit drifted or was tampered with."""
    lines = [
        f"⚠️ GPU 電力制限の変更を検知しました: `{vm.name}` "
        f"(node: `{vm.node or '-'}`, owner: `@{owner_username}`)"
    ]
    if result.config_tampered:
        lines.append(
            "- 設定ファイル (`/etc/mlgate/power-limit.json`) の削除または改ざんを検知し、復元しました。"
        )
    for entry in result.gpus:
        if not entry.changed and entry.reset_ok:
            continue
        safe_name = _sanitize_guest_text(entry.name, max_len=80)
        if entry.reset_ok:
            lines.append(
                f"- GPU {entry.index} (`{safe_name}`): "
                f"`{_format_watts(entry.previous_watts)}` → `{entry.target_watts}W` へリセット済み"
            )
        else:
            safe_err = _sanitize_guest_text(entry.error or "不明なエラー", max_len=160)
            lines.append(
                f"- GPU {entry.index} (`{safe_name}`): "
                f"`{_format_watts(entry.previous_watts)}` → `{entry.target_watts}W` リセット失敗 "
                f"({safe_err})"
            )
    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert("\n".join(lines)),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_gpu_power_limit_reset_dm(
    vm: Vm,
    result: GpuPowerLimitCheckResult,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render owner DM warning when GPU power limit was changed and reset."""
    has_gpu_drift = any(entry.changed or not entry.reset_ok for entry in result.gpus)
    if has_gpu_drift:
        header = f"⚠️ VM `{vm.name}` の GPU 電力制限が変更されていたため、規定値へリセットしました。"
    else:
        header = f"⚠️ VM `{vm.name}` の GPU 電力制限設定ファイルが変更・削除されていたため、復元しました。"
    lines = [
        header,
        "電源容量保護のため、GPU の電力制限（Power Limit）および設定ファイルは変更しないでください。",
    ]
    if result.config_tampered and not has_gpu_drift:
        lines.append("- 対象: `/etc/mlgate/power-limit.json`")
    for entry in result.gpus:
        if entry.changed or not entry.reset_ok:
            safe_name = _sanitize_guest_text(entry.name, max_len=80)
            lines.append(
                f"- GPU {entry.index} (`{safe_name}`): "
                f"`{_format_watts(entry.previous_watts)}` → `{entry.target_watts}W`"
            )
    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert("\n".join(lines)),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_gpu_power_limit_check_failed_alert(
    vm: Vm,
    owner_username: str,
    error: str,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#alerts`` warning when GPU power limit enforcement cannot run on a VM."""
    safe_err = _sanitize_guest_text(error, max_len=300)
    content = (
        f"⚠️ GPU 電力制限の監視・適用に失敗しました: `{vm.name}` "
        f"(node: `{vm.node or '-'}`, owner: `@{owner_username}`)\n"
        f"- 理由: {safe_err}\n"
        "- `qemu-guest-agent` や `/usr/local/sbin/mlgate-gpu-power-limit` の状態を確認してください。"
    )
    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert(content),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def _short_sha(sha: str | None) -> str:
    if not sha:
        return "unknown"
    return sha[:7]


def render_git_sync_admin(
    *,
    branch: str,
    old_sha: str | None,
    new_sha: str,
    commit_subject: str | None = None,
    sync_result: SyncMachinesResult | None = None,
    readme_sync: ReadmeSyncResult | None = None,
    ci_passed: bool | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` notice when git tracking syncs or advances."""
    if old_sha and old_sha != new_sha:
        header = (
            f"🔄 git `{branch}` に追従しました: "
            f"`{_short_sha(old_sha)}` → `{_short_sha(new_sha)}`"
        )
    else:
        header = f"🔄 git `{branch}` を同期しました: `{_short_sha(new_sha)}`"
    lines = [header]
    if commit_subject:
        lines.append(f"- コミット: {commit_subject}")
    if sync_result is not None:
        if sync_result.added:
            lines.append(f"- 新規ノード登録: {', '.join(sync_result.added)}")
        if sync_result.updated:
            lines.append(f"- 定義更新: {', '.join(sync_result.updated)}")
        if sync_result.retiring:
            lines.append(f"- 取り外し開始: {', '.join(sync_result.retiring)}")
        if sync_result.alerts_synced:
            lines.append("- Prometheus アラートルールを同期しました")
    if readme_sync is not None and (
        readme_sync.edited or readme_sync.reposted or readme_sync.deleted
    ):
        parts: list[str] = []
        if readme_sync.edited:
            parts.append(f"更新 {readme_sync.edited}")
        if readme_sync.reposted:
            parts.append(f"再投稿 {readme_sync.reposted}")
        if readme_sync.deleted:
            parts.append(f"削除 {readme_sync.deleted}")
        lines.append(f"- `#readme` を同期しました（{' / '.join(parts)}）")
    if ci_passed is True:
        lines.append("- CI: 通過済み")
    elif ci_passed is False:
        lines.append("- CI: 未完了/失敗（自動更新は待機）")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_self_update_failed(
    error: str | None, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` / ``#alerts`` message when self-update fails or rolls back."""
    content = f"🚨 `ml-gate` 自動更新エラー/ロールバック: {error or '不明'}"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_self_updated(
    new_sha: str | None,
    *,
    old_sha: str | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` message when ``ml-gate`` self-update succeeds."""
    if old_sha and old_sha != new_sha:
        content = (
            f"🔄 `ml-gate` を自動更新しました"
            f"（`{_short_sha(old_sha)}` → `{_short_sha(new_sha)}`）。"
            "サービスを再起動します。"
        )
    else:
        content = f"🔄 `ml-gate` を `{_short_sha(new_sha)}` に自動更新しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_startup(
    *,
    commit_sha: str | None = None,
    branch: str | None = None,
    commit_subject: str | None = None,
    env_name: str = "prod",
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#admin`` notice when ``ml-gate`` starts up and connects to Discord."""
    meta_parts = [f"env: `{env_name}`"]
    if commit_sha:
        commit_part = f"commit: `{_short_sha(commit_sha)}`"
        if branch:
            commit_part = f"{commit_part} / `{branch}`"
        meta_parts.append(commit_part)
    lines = [f"🚀 `ml-gate` が起動しました（{', '.join(meta_parts)}）"]
    if commit_subject:
        lines.append(f"- コミット: {commit_subject}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_confirm_prompt(
    title: str,
    description: str,
    confirm_custom_id: str,
    cancel_custom_id: str,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ephemeral 60-second confirmation prompt with confirm/cancel buttons."""
    embed = EmbedSpec(title=title, description=description, color=_COLOR_WARNING)
    row = ActionRowSpec(
        components=(
            ButtonSpec(label="実行する", custom_id=confirm_custom_id, style="danger"),
            ButtonSpec(
                label="キャンセル", custom_id=cancel_custom_id, style="secondary"
            ),
        )
    )
    return _apply_env_tag(
        DiscordMessage(embeds=(embed,), components=(row,), ephemeral=True),
        env_tag,
    )


def render_error(message: str, *, env_tag: str = "") -> DiscordMessage:
    """Render ephemeral error message."""
    return _apply_env_tag(
        DiscordMessage(content=f"❌ {message}", ephemeral=True), env_tag
    )


def render_user_command_error_alert(
    *,
    command: str,
    actor_name: str,
    actor_discord_id: str,
    error_type: str,
    error_message: str,
    is_system_error: bool = False,
    arguments: Mapping[str, str] | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#alerts`` notice when a non-admin user's command fails."""
    icon = "🚨" if is_system_error else "⚠️"
    safe_cmd = _sanitize_guest_text(command, max_len=80)
    safe_actor = _sanitize_guest_text(actor_name, max_len=80)
    safe_id = _sanitize_guest_text(actor_discord_id, max_len=40)
    safe_type = _sanitize_guest_text(error_type, max_len=80)
    safe_err = _sanitize_guest_text(error_message, max_len=1000)

    lines = [
        f"{icon} 一般ユーザーのコマンド実行がエラーで失敗しました: `{safe_cmd}`",
        f"- 実行者: `@{safe_actor}` (Discord ID: `{safe_id}`)",
    ]
    if arguments:
        arg_parts = [
            f"`{_sanitize_guest_text(k, max_len=40)}={_sanitize_guest_text(v, max_len=120)}`"
            for k, v in arguments.items()
        ]
        lines.append(f"- 引数: {', '.join(arg_parts)}")
    lines.append(f"- エラー種別: `{safe_type}`")
    lines.append(f"- エラー内容: {safe_err}")

    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert("\n".join(lines)),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_tailscale_invite_pending_alert(
    *,
    command: str,
    username: str,
    discord_id: str,
    ts_email: str,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#alerts`` notice when a user runs a command before Tailscale invite completion."""
    safe_cmd = _sanitize_guest_text(command, max_len=80)
    safe_user = _sanitize_guest_text(username, max_len=80)
    safe_id = _sanitize_guest_text(discord_id, max_len=40)
    safe_email = _sanitize_guest_text(ts_email, max_len=160)

    lines = [
        f"⚠️ Tailscale 招待未完了のユーザーがコマンドを実行しました: `{safe_cmd}`",
        f"- 実行者: `@{safe_user}` (<@{safe_id}>, Discord ID: `{safe_id}`)",
        f"- Tailscale アカウント: `{safe_email}`",
        "- 対応: Tailscale 管理画面の **Users → Invite external users** で招待済みか確認するか、本人に招待（メールまたは招待リンク）からの参加完了を案内してください。",
    ]
    return _apply_env_tag(
        DiscordMessage(
            content=_truncate_alert("\n".join(lines)),
            ephemeral=False,
            suppress_mentions=True,
        ),
        env_tag,
    )


# ---------------------------------------------------------------------------
# Persistent #readme channel
# ---------------------------------------------------------------------------

README_MAX_MESSAGE_LEN = 1900

_MERMAID_BLOCK_RE = re.compile(r"```mermaid[^\n]*\n.*?```[ \t]*\n?", re.DOTALL)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _split_markdown_sections(text: str) -> list[str]:
    sections: list[str] = []
    current: list[str] = []
    in_fence = False

    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        elif (
            not in_fence
            and line.startswith("## ")
            and any(ln.strip() for ln in current)
        ):
            sections.append("\n".join(current).strip())
            current = []
        current.append(line)

    if any(ln.strip() for ln in current):
        sections.append("\n".join(current).strip())
    return sections


def _split_oversized_block(block: str, max_len: int) -> list[str]:
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    open_fence: str | None = None

    def _flush() -> None:
        nonlocal current_lines, current_len
        if not current_lines:
            return
        body = "\n".join(current_lines)
        if open_fence is not None:
            body += "\n```"
        body = body.strip()
        if body:
            chunks.append(body)
        current_lines = [open_fence] if open_fence is not None else []
        current_len = len(open_fence) if open_fence is not None else 0

    for raw_line in block.splitlines():
        stripped = raw_line.lstrip()
        is_fence_line = stripped.startswith("```")
        close_reserve = 4 if open_fence is not None and not is_fence_line else 0
        line_segments = (
            [raw_line]
            if len(raw_line) <= max_len - 16
            else [
                raw_line[i : i + max_len - 16]
                for i in range(0, len(raw_line), max_len - 16)
            ]
        )

        for seg in line_segments:
            sep = 1 if current_lines else 0
            if current_lines and current_len + sep + len(seg) + close_reserve > max_len:
                _flush()
                sep = 1 if current_lines else 0
            current_lines.append(seg)
            current_len += sep + len(seg)

        if is_fence_line:
            open_fence = None if open_fence is not None else stripped

    if current_lines and not (
        open_fence is not None
        and len(current_lines) == 1
        and current_lines[0] == open_fence
    ):
        body = "\n".join(current_lines)
        if open_fence is not None:
            body += "\n```"
        body = body.strip()
        if body:
            chunks.append(body)

    return chunks


def render_readme_pages(
    markdown_text: str, *, env_tag: str = ""
) -> tuple[DiscordMessage, ...]:
    """Split a Markdown user guide into Discord-safe ``#readme`` pages."""
    cleaned = _MERMAID_BLOCK_RE.sub("", markdown_text)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned).strip()
    if not cleaned:
        return ()

    sections = _split_markdown_sections(cleaned)
    raw_pages: list[str] = []
    buf = ""

    for section in sections:
        if len(section) > README_MAX_MESSAGE_LEN:
            if buf:
                raw_pages.append(buf)
                buf = ""
            raw_pages.extend(_split_oversized_block(section, README_MAX_MESSAGE_LEN))
            continue

        if not buf:
            buf = section
        elif len(buf) + 2 + len(section) <= README_MAX_MESSAGE_LEN:
            buf = f"{buf}\n\n{section}"
        else:
            raw_pages.append(buf)
            buf = section

    if buf:
        raw_pages.append(buf)

    messages: list[DiscordMessage] = []
    for idx, content in enumerate(raw_pages):
        msg = DiscordMessage(
            content=content,
            ephemeral=False,
            suppress_mentions=True,
        )
        if idx == len(raw_pages) - 1:
            msg = _apply_env_tag(msg, env_tag)
        messages.append(msg)
    return tuple(messages)


def render_template_rebuild_result(
    result: RebuildNodeTemplatesResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#admin`` / ``#alerts`` report for VM template rebuild."""
    if result.error is not None:
        content = (
            f"🚨 ノード `{result.node.name}` のベースイメージ（VM テンプレート）再構築に失敗しました。\n"
            f"- エラー: {result.error}\n"
            "- 既存テンプレートは維持されており、新規 `/request` への影響はありません。"
        )
        return _apply_env_tag(
            DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
            env_tag,
        )

    lines = [
        f"🔄 ノード `{result.node.name}` のベースイメージ（VM テンプレート）を更新しました（rev: `{result.revision}`）。",
    ]
    if result.built_templates:
        tpl_items = ", ".join(
            f"`{t.image}:{t.vendor}`→`{t.vmid}` (`{t.name}`)"
            for t in result.built_templates
        )
        lines.append(f"- 更新テンプレート: {tpl_items}")
    elif result.active_vmids:
        vmid_items = ", ".join(
            f"`{k}`→`{v}`" for k, v in sorted(result.active_vmids.items())
        )
        lines.append(f"- アクティブ VMID: {vmid_items}")
    if result.removed_vmids:
        removed_text = ", ".join(f"`{v}`" for v in result.removed_vmids)
        lines.append(f"- 旧テンプレート自動回収: {removed_text}")
    if result.retained_vmids:
        retained_text = ", ".join(f"`{v}`" for v in result.retained_vmids)
        lines.append(
            f"- 既存 VM 参照中のため保持: {retained_text}（参照 0 件になり次第自動回収）"
        )
    if result.cleanup_error:
        lines.append(
            f"- ⚠️ 旧テンプレート回収エラー（切替は完了）: {result.cleanup_error}"
        )
    return _apply_env_tag(
        DiscordMessage(
            content="\n".join(lines), ephemeral=False, suppress_mentions=True
        ),
        env_tag,
    )
