"""Pure presentation functions converting core results into ``DiscordMessage`` specs."""

from collections.abc import Sequence
from datetime import datetime

from mlgate_core.types import (
    ActionRowSpec,
    AddKeysResult,
    ButtonSpec,
    ConfigListResult,
    ConfigResetResult,
    ConfigSetResult,
    DeleteUserResult,
    DesktopControlResult,
    DesktopCredentials,
    DiscordMessage,
    EmbedFieldSpec,
    EmbedSpec,
    ListKeysResult,
    MachineStatusEntry,
    MachineSyncResult,
    MachineVisualStatus,
    MaintenanceControlResult,
    OnboardMachineResult,
    PackageAddResult,
    PackageDecisionResult,
    PackageListResult,
    PackageRecord,
    PackageRemoveResult,
    PackageRequestResult,
    PurgedUserSummary,
    RegisterResult,
    ReleaseMachinesResult,
    RemoveKeyResult,
    RequestMachinesResult,
    RestoreUserResult,
    SelectMenuSpec,
    SelectOptionSpec,
    StatusDetailResult,
    StatusListResult,
    User,
    WipeMachinesResult,
)

STATUS_PAGE_SIZE = 20

VISUAL_STATUS_ICON: dict[MachineVisualStatus, str] = {
    "down": "⚫",
    "maintenance": "🟡",
    "occupied": "🔴",
    "idle_leftover": "🟠",
    "idle": "🟢",
}

_VISUAL_STATUS_LABEL: dict[MachineVisualStatus, str] = {
    "down": "応答なし",
    "maintenance": "メンテ中",
    "occupied": "占有中",
    "idle_leftover": "空き（残りあり）",
    "idle": "空き",
}

_COLOR_INFO = 0x3498DB
_COLOR_SUCCESS = 0x2ECC71
_COLOR_WARNING = 0xF39C12
_COLOR_DANGER = 0xE74C3C

_DM_BLOCKED_WARNING = (
    "\n\n⚠️ **注意**: DM を送信できませんでした。"
    "サーバーのメンバーからのダイレクトメッセージを受け取れる設定にしてください。"
)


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


def _format_gpu_summary(entry: MachineStatusEntry) -> str:
    metrics = entry.metrics
    if metrics is None or not metrics.gpus:
        return "—"
    avg_util = sum(g.utilization_ratio for g in metrics.gpus) / len(metrics.gpus)
    used_gb = sum(g.memory_used_bytes for g in metrics.gpus) / (1024**3)
    total_gb = sum(g.memory_total_bytes for g in metrics.gpus) / (1024**3)
    return f"GPU {avg_util * 100:.0f}%・{used_gb:.0f}/{total_gb:.0f}GB"


def _format_status_line(entry: MachineStatusEntry, now: datetime) -> str:
    icon = VISUAL_STATUS_ICON[entry.visual_status]
    tags_text = f"[{' '.join(entry.machine.tags)}]" if entry.machine.tags else "[]"
    metrics = entry.metrics

    if entry.visual_status == "down":
        down_s = metrics.down_since_seconds if metrics is not None else None
        return (
            f"{icon} **{entry.machine.name}** {tags_text}  "
            f"{_format_down_elapsed(down_s)}"
        )

    if entry.visual_status == "maintenance":
        detail = "メンテ中"
    elif entry.visual_status == "occupied" and metrics is not None:
        rem = _format_remaining(metrics.holder_expires, now)
        q_len = len(metrics.queue)
        q_suffix = f"・予約{q_len}" if q_len > 0 else ""
        detail = f"@{metrics.holder} {rem}{q_suffix}"
    elif entry.visual_status == "idle_leftover" and metrics is not None:
        users = ", ".join(sorted({f"@{u}" for u, _ in metrics.leftovers}))
        detail = f"{users} のジョブが動作中"
    else:
        detail = "—"

    gpu_summary = _format_gpu_summary(entry)
    return f"{icon} **{entry.machine.name}** {tags_text}  {detail}  {gpu_summary}"


def _format_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M UTC")


# ---------------------------------------------------------------------------
# Status board & /status
# ---------------------------------------------------------------------------


def render_status_board_page(
    entries: Sequence[MachineStatusEntry],
    collected_at: datetime,
    *,
    page: int = 0,
    total_pages: int = 1,
    env_tag: str = "",
) -> DiscordMessage:
    """Render one 20-machine page for the persistent ``#ml-status`` board."""
    lines = [_format_status_line(e, collected_at) for e in entries]
    body = "\n".join(lines) if lines else "登録されているマシンはありません。"
    page_suffix = f" ({page + 1}/{total_pages})" if total_pages > 1 else ""
    embed = EmbedSpec(
        title=f"ML マシン稼働状況{page_suffix}",
        description=body,
        color=_COLOR_INFO,
        footer=f"取得: {collected_at.strftime('%H:%M')}",
    )
    rows: list[ActionRowSpec] = [
        ActionRowSpec(
            components=(
                ButtonSpec(
                    label="自分のマシン",
                    custom_id="board:mine",
                    style="secondary",
                ),
            )
        )
    ]
    if entries:
        options = tuple(
            SelectOptionSpec(
                label=entry.machine.name,
                value=entry.machine.name,
                description=_VISUAL_STATUS_LABEL[entry.visual_status],
            )
            for entry in entries[:25]
        )
        rows.append(
            ActionRowSpec(
                components=(
                    SelectMenuSpec(
                        custom_id=f"board:detail:{page}",
                        placeholder="詳細を見るマシンを選択",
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
    """Render ephemeral ``/status`` list with refresh, paging, and machine select."""
    lines = [_format_status_line(e, result.collected_at) for e in result.entries]
    body = "\n".join(lines) if lines else "条件に一致するマシンはありません。"
    page_suffix = (
        f" ({result.page + 1}/{result.total_pages})" if result.total_pages > 1 else ""
    )
    embed = EmbedSpec(
        title=f"マシン状況一覧 [{result.selector}]{page_suffix}",
        description=body,
        color=_COLOR_INFO,
        footer=f"取得: {result.collected_at.strftime('%H:%M')}",
    )

    buttons: list[ButtonSpec] = [
        ButtonSpec(
            label="更新",
            custom_id=f"status:refresh:{result.selector}:{result.page}",
            style="primary",
        )
    ]
    if result.total_pages > 1:
        buttons.append(
            ButtonSpec(
                label="前へ",
                custom_id=f"status:page:{result.selector}:{max(0, result.page - 1)}",
                style="secondary",
                disabled=result.page <= 0,
            )
        )
        buttons.append(
            ButtonSpec(
                label="次へ",
                custom_id=(
                    f"status:page:{result.selector}:"
                    f"{min(result.total_pages - 1, result.page + 1)}"
                ),
                style="secondary",
                disabled=result.page >= result.total_pages - 1,
            )
        )

    rows: list[ActionRowSpec] = [ActionRowSpec(components=tuple(buttons))]
    if result.entries:
        options = tuple(
            SelectOptionSpec(
                label=entry.machine.name,
                value=entry.machine.name,
                description=_VISUAL_STATUS_LABEL[entry.visual_status],
            )
            for entry in result.entries[:25]
        )
        rows.append(
            ActionRowSpec(
                components=(
                    SelectMenuSpec(
                        custom_id="status:select",
                        placeholder="詳細を見るマシンを選択",
                        options=options,
                    ),
                )
            )
        )

    return _apply_env_tag(
        DiscordMessage(
            embeds=(embed,),
            components=tuple(rows),
            ephemeral=True,
            suppress_mentions=True,
        ),
        env_tag,
    )


def render_status_detail(
    result: StatusDetailResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral ``/status <machine>`` detailed embed."""
    m = result.machine
    metrics = result.metrics
    icon = VISUAL_STATUS_ICON[result.visual_status]
    status_label = _VISUAL_STATUS_LABEL[result.visual_status]

    fields: list[EmbedFieldSpec] = []
    if metrics is None:
        fields.append(EmbedFieldSpec(name="状態", value=f"{icon} {status_label}"))
    else:
        if metrics.holder:
            rem = _format_remaining(metrics.holder_expires, result.collected_at)
            occ_val = f"@{metrics.holder}（{rem}）"
        else:
            occ_val = "空き"
        if metrics.queue:
            q_str = " → ".join(f"@{u} ({dur // 3600}h)" for u, dur in metrics.queue)
            occ_val = f"{occ_val}\n予約: {q_str}"
        fields.append(EmbedFieldSpec(name="占有", value=occ_val))

        if metrics.gpus:
            gpu_lines: list[str] = []
            for gpu in metrics.gpus:
                used_gb = gpu.memory_used_bytes / (1024**3)
                total_gb = gpu.memory_total_bytes / (1024**3)
                owners = ", ".join(f"@{u}({k})" for u, k, _ in gpu.user_memories)
                owner_part = f"  {owners}" if owners else ""
                gpu_lines.append(
                    f"`{gpu.index}`: {gpu.name}  {gpu.utilization_ratio * 100:.0f}%  "
                    f"{used_gb:.1f}/{total_gb:.0f}GB  "
                    f"{gpu.temperature_celsius:.0f}°C  {gpu.power_watts:.0f}W"
                    f"{owner_part}"
                )
            fields.append(EmbedFieldSpec(name="GPU", value="\n".join(gpu_lines)))

        mem_used_gb = metrics.mem_used_bytes / (1024**3)
        mem_total_gb = metrics.mem_total_bytes / (1024**3)
        fields.append(
            EmbedFieldSpec(
                name="CPU・メモリ",
                value=(
                    f"load1: {metrics.load1:.2f} / {metrics.cpu_cores} cores\n"
                    f"RAM: {mem_used_gb:.1f} / {mem_total_gb:.1f} GB"
                ),
                inline=True,
            )
        )
        fields.append(
            EmbedFieldSpec(
                name="ディスク・NAS",
                value=(
                    f"`/`: {metrics.disk_root_ratio * 100:.0f}%  "
                    f"`/home`: {metrics.disk_home_ratio * 100:.0f}%\n"
                    f"NAS: {'マウント済み' if metrics.nas_mounted else '未マウント'}"
                ),
                inline=True,
            )
        )
        logged_in = (
            ", ".join(f"@{u}" for u in metrics.logged_in_users)
            if metrics.logged_in_users
            else "なし"
        )
        leftover = (
            ", ".join(f"@{u}({kind})" for u, kind in metrics.leftovers)
            if metrics.leftovers
            else "なし"
        )
        fields.append(
            EmbedFieldSpec(
                name="ログイン中 / 残りプロセス",
                value=f"ログイン: {logged_in}\n残り: {leftover}",
            )
        )
        if metrics.reboot_required_days > 0:
            fields.append(
                EmbedFieldSpec(
                    name="再起動待ち",
                    value=f"OS 更新のため再起動待ち（{metrics.reboot_required_days}日経過）",
                )
            )

    pkg_summary = "同期済み" if m.packages_synced else "未同期（再適用待ち）"
    if result.package_statuses:
        pkg_lines = [f"`{name}`: {st.state}" for name, st in result.package_statuses]
        pkg_summary = f"{pkg_summary}\n" + "\n".join(pkg_lines[:10])
    fields.append(EmbedFieldSpec(name="パッケージ", value=pkg_summary))

    tags_str = ", ".join(m.tags) if m.tags else "なし"
    ts_host = f"{m.name}.{result.tailnet}" if result.tailnet else m.name
    fields.append(
        EmbedFieldSpec(
            name="タグ・IP・接続先",
            value=f"タグ: `{tags_str}`\nLAN IP: `{m.ip}`\nTailscale: `{ts_host}`",
        )
    )

    embed = EmbedSpec(
        title=f"{icon} {m.name}（{status_label}）",
        color=_COLOR_INFO,
        fields=tuple(fields),
        footer=f"データの時刻: {result.collected_at.strftime('%H:%M')}",
    )
    row = ActionRowSpec(
        components=(
            ButtonSpec(
                label="更新",
                custom_id=f"status:detail:{m.name}",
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
            f"Tailscale メール: `{result.user.ts_email}`）。"
        )
        if result.ts_email_changed:
            msg += (
                f"\n既存の Tailscale 招待 {result.invites_cleared} 件を整理しました。"
            )
    else:
        lines = [
            f"利用者登録が完了しました（ユーザー名: `{result.user.username}`, "
            f"UID: `{result.user.uid}`, Tailscale メール: `{result.user.ts_email}`）。"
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


def render_admin_user_registered(user: User, *, env_tag: str = "") -> DiscordMessage:
    """Render ``#ml-admin`` audit message for a new user registration."""
    content = (
        f"🆕 新規利用者登録: `{user.username}` (<@{user.discord_id}>, "
        f"UID: `{user.uid}`, Tailscale: `{user.ts_email}`)"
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
    for machine, ok, err in result.machine_results:
        lines.append(f"- `{machine}`: {'無効化完了' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_admin_delete_scheduled(
    user: User, delete_at: datetime, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` notice for scheduled deletion."""
    content = (
        f"🗑️ 削除予定を登録しました: `{user.username}` (<@{user.discord_id}>)\n"
        f"削除実行予定日時: {_format_dt(delete_at)}\n"
        f"元に戻すには `/restore {user.username}` を実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_restore_user_reply(
    result: RestoreUserResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/restore``."""
    lines = [f"利用者 `{result.user.username}` を復元しました。"]
    for machine, ok, err in result.machine_results:
        lines.append(f"- `{machine}`: {'有効化完了' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_admin_user_restored(user: User, *, env_tag: str = "") -> DiscordMessage:
    """Render ``#ml-admin`` audit message for user restore."""
    content = f"♻️ 利用者を復元しました: `{user.username}` (<@{user.discord_id}>)"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_user_purged(
    summary: PurgedUserSummary, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` report when due deletion executes."""
    lines = [f"🧹 利用者 `{summary.user.username}` の本削除を実行しました。"]
    lines.append(f"- NAS 個人フォルダ削除: {'完了' if summary.nas_removed else '失敗'}")
    for machine, ok, err in summary.machine_results:
        lines.append(f"- `{machine}`: {'削除完了' if ok else f'再試行待ち ({err})'}")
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
    if result.machine_results:
        lines.append("マシン反映:")
        for machine, ok, err in result.machine_results:
            lines.append(
                f"- `{machine}`: {'反映済み' if ok else f'未反映（後で再試行: {err}）'}"
            )
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_remove_key_reply(
    result: RemoveKeyResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/key remove``."""
    label = result.removed_key.comment or result.removed_key.fingerprint
    lines = [f"公開鍵 `{label}` (`{result.removed_key.fingerprint}`) を削除しました。"]
    for machine, ok, err in result.machine_results:
        lines.append(
            f"- `{machine}`: {'反映済み' if ok else f'未反映（後で再試行: {err}）'}"
        )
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
# Occupancy replies & notifications
# ---------------------------------------------------------------------------


def render_request_reply(
    result: RequestMachinesResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/request``."""
    lines: list[str] = []
    for out in result.outcomes:
        if not out.ok:
            lines.append(f"- `{out.machine}`: ❌ 失敗 ({out.error})")
            continue
        if out.status == "acquired":
            msg = f"- `{out.machine}`: 🟢 占有を開始しました（期限: {_format_dt(out.expires)}、すぐ使えます）"
        else:
            msg = f"- `{out.machine}`: 🟡 予約に入りました（順番: {out.position}番目）"
        if out.first_time_machine:
            if out.dm_blocked:
                msg += " ※初めて使うマシンですが、DM を送信できませんでした（Tailscale の招待はメールにも届きます）"
            else:
                msg += " ※初めて使うマシンのため、DM の Tailscale 招待を承認してから接続してください"
        if out.desktop_error:
            msg += f" ⚠️ デスクトップ準備失敗: {out.desktop_error}"
        lines.append(msg)
    content = "\n".join(lines)
    if any(out.dm_blocked for out in result.outcomes):
        content += _DM_BLOCKED_WARNING
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_release_reply(
    result: ReleaseMachinesResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/release``."""
    lines: list[str] = []
    for out in result.outcomes:
        if not out.ok:
            lines.append(f"- `{out.machine}`: ❌ 失敗 ({out.error})")
        elif out.status == "handover":
            lines.append(
                f"- `{out.machine}`: 明け渡しました（次の占有者: `@{out.new_holder}`）"
            )
        elif out.status == "released":
            lines.append(f"- `{out.machine}`: 占有を終了しました")
        elif out.status == "unbooked":
            lines.append(f"- `{out.machine}`: 予約を取り消しました")
        else:
            lines.append(f"- `{out.machine}`: 占有・予約はありませんでした")
    content = "\n".join(lines)
    if any(out.dm_blocked for out in result.outcomes):
        content += _DM_BLOCKED_WARNING
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_wipe_reply(
    result: WipeMachinesResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/wipe``."""
    lines = [f"`{result.user.username}` のデータ削除結果:"]
    for out in result.outcomes:
        if not out.ok:
            lines.append(f"- `{out.machine}`: ❌ 失敗 ({out.error})")
        else:
            lines.append(f"- `{out.machine}`: ✅ アカウント・ホームを削除しました")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_desktop_reply(
    result: DesktopControlResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/desktop on|off``."""
    action_label = "有効化" if result.state == "on" else "停止"
    lines: list[str] = []
    for out in result.outcomes:
        if not out.ok:
            lines.append(f"- `{out.machine}`: ❌ {action_label}失敗 ({out.error})")
        elif result.state == "on":
            if out.dm_blocked:
                lines.append(
                    f"- `{out.machine}`: ✅ リモートデスクトップを有効化しました（接続情報の DM 送信に失敗しました）"
                )
            else:
                lines.append(
                    f"- `{out.machine}`: ✅ リモートデスクトップを有効化しました（接続情報を DM で送信しました）"
                )
        else:
            lines.append(f"- `{out.machine}`: ✅ リモートデスクトップを停止しました")
    content = "\n".join(lines)
    if any(out.dm_blocked for out in result.outcomes):
        content += _DM_BLOCKED_WARNING
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_maintenance_reply(
    result: MaintenanceControlResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/maintenance``."""
    state_label = "開始" if result.maintenance else "終了"
    lines: list[str] = []
    for out in result.outcomes:
        if not out.ok:
            lines.append(f"- `{out.machine}`: ❌ 失敗 ({out.error})")
        else:
            lines.append(f"- `{out.machine}`: メンテナンスを{state_label}しました")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_tailscale_invite_dm(
    machine: str,
    invite_url: str | None,
    ts_email: str,
    *,
    user_guide_url: str | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM containing Tailscale device-sharing invite link."""
    lines = [
        f"🔗 マシン `{machine}` の Tailscale 共有招待を送りました（宛先: `{ts_email}`）。"
    ]
    if invite_url:
        lines.append(f"招待リンク: {invite_url}")
    if user_guide_url:
        lines.append(f"利用ガイド: {user_guide_url}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_desktop_credentials_dm(
    machine: str,
    creds: DesktopCredentials,
    *,
    tailnet: str = "",
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM with RDP and Sunshine connection credentials."""
    host = f"{machine}.{tailnet}" if tailnet else machine
    content = (
        f"🖥️ `{machine}` のリモートデスクトップ接続情報:\n"
        f"- ユーザー名: `{creds.user}`\n"
        f"- パスワード: `{creds.password}`\n"
        f"- RDP: `{host}:{creds.rdp_port}`\n"
        f"- Sunshine Web UI: `https://{host}:{creds.sunshine_port}`"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_desktop_recover_failed_dm(
    machine: str, error: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM asking holder to re-run ``/desktop on`` after reboot recovery failure."""
    content = (
        f"⚠️ `{machine}` の再起動後にリモートデスクトップの自動復旧に失敗しました（{error}）。\n"
        f"`/desktop {machine} on` をもう一度実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_tailscale_revoke_notice(
    username: str,
    ts_email: str,
    machine: str,
    user_id: int,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#ml-admin`` Tailscale manual revoke notice with ``[済み]`` button."""
    content = (
        f"🔐 取り消す Tailscale 共有: 利用者 `{username}` (`{ts_email}`) / マシン `{machine}`\n"
        "管理コンソールで共有を revoke したら［済み］を押してください。"
    )
    row = ActionRowSpec(
        components=(
            ButtonSpec(
                label="済み",
                custom_id=f"ts_revoke:{user_id}:{machine}",
                style="success",
            ),
        )
    )
    return _apply_env_tag(
        DiscordMessage(content=content, components=(row,), ephemeral=False),
        env_tag,
    )


def render_activity_acquired(
    machine: str, username: str, expires: datetime | None, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for occupancy acquisition."""
    content = f"🔴 `{machine}`: @{username} が占有を開始しました（期限: {_format_dt(expires)}）"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_booked(
    machine: str, username: str, position: int, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for queue booking."""
    content = f"🟡 `{machine}`: @{username} が予約しました（順番: {position}番目）"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_released(
    machine: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for occupancy release."""
    content = f"🟢 `{machine}`: @{username} が占有を終了しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_handover(
    machine: str, old_user: str | None, new_user: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for handover."""
    old_part = f"@{old_user} から " if old_user else ""
    content = f"🔄 `{machine}`: {old_part}@{new_user} へ占有が明け渡されました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_expired(
    machine: str, old_user: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for occupancy expiry."""
    content = f"⏰ `{machine}`: @{old_user} の占有期限が終了しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_user_reboot(
    machine: str, username: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for user ``sudo reboot``."""
    content = f"🔁 `{machine}`: @{username} が `sudo reboot` を実行して再起動しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_activity_maintenance(
    machine: str, enabled: bool, actor_name: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for maintenance mode transition."""
    state = "開始" if enabled else "終了"
    content = f"🛠️ `{machine}`: @{actor_name} がメンテナンスを{state}しました"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


def render_handover_old_dm(
    machine: str, new_user: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM sent to previous holder upon handover."""
    content = (
        f"🔄 `{machine}` の占有が `{new_user}` へ明け渡されました。"
        "実行中のプロセスとコンテナは停止されました。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_handover_new_dm(
    machine: str,
    expires: datetime | None,
    *,
    tailnet: str = "",
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM sent to new holder upon handover."""
    host = f"{machine}.{tailnet}" if tailnet else machine
    content = (
        f"🟢 `{machine}` の順番が回ってきました！占有を開始します（期限: {_format_dt(expires)}）。\n"
        f"接続例: `ssh {host}`"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_expired_dm(machine: str, *, env_tag: str = "") -> DiscordMessage:
    """Render DM sent to previous holder on idle expiry."""
    content = (
        f"⏰ `{machine}` の占有期限が切れました（プロセスは動作中のままです）。\n"
        "再ログインするには `/request` を実行してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_booked_dm(
    machine: str, queued_user: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM sent to current holder when another user books the machine."""
    content = (
        f"📌 `{machine}` に `{queued_user}` から予約が入りました。"
        "期限になるとプロセスが停止され、次の予約者へ明け渡されます。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_expiring_dm(
    machine: str,
    expires: datetime | None,
    *,
    has_queue: bool = False,
    env_tag: str = "",
) -> DiscordMessage:
    """Render DM warning holder that occupancy expires soon."""
    content = (
        f"⏳ `{machine}` の占有期限が近づいています（期限: {_format_dt(expires)}）。"
    )
    if has_queue:
        content += "\n⚠️ 予約者がいるため、期限になるとプロセスが停止されます。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_leftover_killed_dm(
    machine: str, new_holder: str | None, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM informing a user their leftover processes were stopped."""
    by_text = f"（次の占有者: `{new_holder}`）" if new_holder else ""
    content = f"🛑 `{machine}` で占有終了後に残っていたあなたのプロセスを停止しました{by_text}。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_admin_unattended_reboot(
    machine: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` message for unattended-upgrade auto reboot."""
    content = f"🔄 `{machine}` は OS 更新反映のため空き状態で自動再起動しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_state_corrupted_alert(machine: str, *, env_tag: str = "") -> DiscordMessage:
    """Render alert for corrupted ``state.json`` detected on a machine."""
    content = (
        f"🚨 `{machine}` の `/etc/mlgate/state.json` が破損していたため、"
        "空き状態として復旧しました。状況を確認してください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------


def render_package_request_reply(
    result: PackageRequestResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/package request``."""
    if result.merged_with_existing:
        content = (
            f"パッケージ `{result.package.name}` はすでに審査待ちのため、"
            "あなたを申請者として追加しました。"
        )
    else:
        content = (
            f"パッケージ `{result.package.name}` の追加申請を受け付けました"
            f"（対象: `{result.package.target}`、バージョン: `{result.candidate_version or '-'}`）。"
            "管理者の承認をお待ちください。"
        )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=True), env_tag)


def render_package_approval_request(
    pkg: PackageRecord,
    requester_name: str,
    candidate_version: str | None,
    description: str | None,
    target_machines: tuple[str, ...],
    *,
    admin_role_id: str | None = None,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#ml-admin`` approval message with ``[承認]`` / ``[却下]`` buttons."""
    mention = f"<@&{admin_role_id}> " if admin_role_id else "@ml-admin "
    embed = EmbedSpec(
        title=f"📦 パッケージ追加申請: {pkg.name}",
        color=_COLOR_WARNING,
        fields=(
            EmbedFieldSpec(name="申請者", value=requester_name, inline=True),
            EmbedFieldSpec(
                name="バージョン", value=candidate_version or "不明", inline=True
            ),
            EmbedFieldSpec(
                name="対象マシン",
                value=", ".join(target_machines) or pkg.target,
            ),
            EmbedFieldSpec(name="説明", value=description or "—"),
            EmbedFieldSpec(name="理由", value=pkg.reason or "—"),
        ),
    )
    row = ActionRowSpec(
        components=(
            ButtonSpec(
                label="承認",
                custom_id=f"pkg_approve:{pkg.id}",
                style="success",
            ),
            ButtonSpec(
                label="却下",
                custom_id=f"pkg_reject:{pkg.id}",
                style="danger",
            ),
        )
    )
    return _apply_env_tag(
        DiscordMessage(
            content=f"{mention}新しいパッケージ申請があります。",
            embeds=(embed,),
            components=(row,),
            ephemeral=False,
        ),
        env_tag,
    )


def render_package_approval_resolved(
    pkg: PackageRecord,
    approved: bool,
    decided_by: str,
    *,
    decided_at: datetime,
    env_tag: str = "",
) -> DiscordMessage:
    """Render updated ``#ml-admin`` approval message with buttons removed."""
    status_text = "承認" if approved else "却下"
    color = _COLOR_SUCCESS if approved else _COLOR_DANGER
    fields = [
        EmbedFieldSpec(name="結果", value=f"{status_text}: {decided_by}", inline=True),
        EmbedFieldSpec(name="日時", value=_format_dt(decided_at), inline=True),
    ]
    if not approved and pkg.reject_reason:
        fields.append(EmbedFieldSpec(name="却下理由", value=pkg.reject_reason))
    embed = EmbedSpec(
        title=f"📦 パッケージ申請（{status_text}）: {pkg.name}",
        color=color,
        fields=tuple(fields),
    )
    return _apply_env_tag(
        DiscordMessage(embeds=(embed,), components=(), ephemeral=False),
        env_tag,
    )


def render_package_decision_dm(
    result: PackageDecisionResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render DM informing requesters of package approval or rejection."""
    if not result.approved:
        reason = result.package.reject_reason or "理由なし"
        content = f"❌ パッケージ `{result.package.name}` の申請は却下されました（理由: {reason}）。"
        return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)

    lines = [f"✅ パッケージ `{result.package.name}` の申請が承認されました。"]
    for machine, ok, err in result.apply_results:
        lines.append(f"- `{machine}`: {'インストール済み' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_package_add_reply(
    result: PackageAddResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/package add``."""
    verb = "対象を更新して反映" if result.updated_existing else "追加して反映"
    lines = [f"パッケージ `{result.package.name}` を{verb}しました:"]
    for machine, ok, err in result.apply_results:
        lines.append(f"- `{machine}`: {'成功' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_package_remove_reply(
    result: PackageRemoveResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/package remove``."""
    scope_text = "全対象から削除" if result.full_removal else "指定対象から除外"
    lines = [f"パッケージ `{result.package.name}` を{scope_text}しました:"]
    for machine, ok, err in result.apply_results:
        lines.append(f"- `{machine}`: {'成功' if ok else f'失敗 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_package_list_reply(
    result: PackageListResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/package list``."""
    if not result.items:
        return _apply_env_tag(
            DiscordMessage(
                content="追加・申請中のパッケージはありません。", ephemeral=True
            ),
            env_tag,
        )
    lines = ["追加・審査待ちパッケージ一覧:"]
    for item in result.items:
        pkg = item.package
        req = ", ".join(item.requester_usernames) or "不明"
        if pkg.state == "pending":
            lines.append(
                f"- ⏳ `{pkg.name}` (対象: `{pkg.target}`, 申請者: {req}) — 審査待ち"
            )
        else:
            st_summary = (
                ", ".join(f"{st.machine}:{st.state}" for st in item.statuses)
                or "反映待ち"
            )
            lines.append(
                f"- 📦 `{pkg.name}` (対象: `{pkg.target}`, 承認: {item.decider_username or '-'}) — {st_summary}"
            )
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_package_failed_alert(
    machine: str, package_name: str, message: str | None, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-alerts`` message when package installation/removal fails."""
    content = (
        f"🚨 パッケージ反映失敗: マシン `{machine}` / パッケージ `{package_name}`\n"
        f"詳細: {message or '不明なエラー'}"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_package_7d_reminder(
    pkg: PackageRecord, *, admin_role_id: str | None = None, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` 7-day reminder for pending package requests."""
    mention = f"<@&{admin_role_id}> " if admin_role_id else "@ml-admin "
    content = (
        f"{mention}パッケージ `{pkg.name}` (対象: `{pkg.target}`) の申請が "
        "7日以上審査待ちのままです。承認または却下を行ってください。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_activity_package_changed(
    action: str, package_name: str, target: str, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-activity`` message for package addition/removal."""
    content = f"📦 パッケージ{action}: `{package_name}`（対象: `{target}`）"
    return _apply_env_tag(
        DiscordMessage(content=content, ephemeral=False, suppress_mentions=True),
        env_tag,
    )


# ---------------------------------------------------------------------------
# Config & Machines & Confirmation
# ---------------------------------------------------------------------------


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
    lines = [
        f"設定 `{result.key}`（スコープ: `{result.scope}`）を "
        f"`{result.old_value}` → `{result.new_value}` に変更しました。"
    ]
    for machine, ok, err in result.machines_pushed:
        lines.append(f"- `{machine}`: {'反映済み' if ok else f'未反映 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_config_reset_reply(
    result: ConfigResetResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ephemeral reply for ``/config reset``."""
    lines = [
        f"設定 `{result.key}`（スコープ: `{result.scope}`）の上書きを解除しました"
        f"（有効値: `{result.effective_value}`）。"
    ]
    for machine, ok, err in result.machines_pushed:
        lines.append(f"- `{machine}`: {'反映済み' if ok else f'未反映 ({err})'}")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=True), env_tag
    )


def render_admin_config_changed(
    key: str,
    scope: str,
    old_val: str,
    new_val: str,
    actor_name: str,
    *,
    env_tag: str = "",
) -> DiscordMessage:
    """Render ``#ml-admin`` audit post for ``/config`` mutation."""
    content = (
        f"⚙️ 設定変更 by `{actor_name}`: `{key}` (`{scope}`) `{old_val}` → `{new_val}`"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_machine_sync_admin(
    result: MachineSyncResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` summary for git sync."""
    if result.error:
        content = f"🚨 git 同期に失敗しました: {result.error}"
        return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)
    lines = ["🔄 git 同期結果:"]
    if result.added:
        lines.append(f"- 新規受け入れ対象: {', '.join(result.added)}")
    if result.updated:
        lines.append(f"- 定義更新: {', '.join(result.updated)}")
    if result.retiring:
        lines.append(f"- 取り外し開始: {', '.join(result.retiring)}")
    if result.tag_conflicts:
        lines.append("⚠️ タグ設定競合（全体設定へフォールバック）:")
        lines.extend(f"  - {c}" for c in result.tag_conflicts)
    if result.base_packages_synced:
        lines.append("- 基本パッケージを同期しました")
    if result.alerts_synced:
        lines.append("- Prometheus アラートルールを同期しました")
    return _apply_env_tag(
        DiscordMessage(content="\n".join(lines), ephemeral=False), env_tag
    )


def render_onboard_progress(
    result: OnboardMachineResult, *, env_tag: str = ""
) -> DiscordMessage:
    """Render ``#ml-admin`` onboarding progress/completion message."""
    steps_str = (
        " → ".join(result.completed_steps) if result.completed_steps else "開始前"
    )
    if result.error:
        content = (
            f"❌ マシン `{result.machine.name}` の受け入れが手順 `{result.failed_step}` で停止しました: "
            f"{result.error}\n完了済み: {steps_str}"
        )
    elif result.ts_login_url and result.machine.state != "active":
        content = (
            f"🔗 マシン `{result.machine.name}` の Tailscale ログインが必要です:\n"
            f"{result.ts_login_url}\n完了済み: {steps_str}"
        )
    else:
        content = (
            f"✅ マシン `{result.machine.name}` の受け入れが完了し公開されました。\n"
            f"完了手順: {steps_str}"
        )
    if result.inventory_warnings:
        content += "\n⚠️ ハードウェア差異: " + "; ".join(result.inventory_warnings)
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_retire_notice_dm(machine: str, *, env_tag: str = "") -> DiscordMessage:
    """Render DM notifying holder/queued users that a machine is retiring."""
    content = (
        f"ℹ️ マシン `{machine}` は取り外し作業に入ったため、新しい占有は受け付けません。"
    )
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


def render_retire_completed(machine: str, *, env_tag: str = "") -> DiscordMessage:
    """Render completion message for machine retirement."""
    content = f"🏁 マシン `{machine}` の取り外し処理が完了しました。"
    return _apply_env_tag(DiscordMessage(content=content, ephemeral=False), env_tag)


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
