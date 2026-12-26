# `/rename`（VM 名称変更）開発記録

ブランチ: `feature/2026-12-26/vm-rename`（worktree: `.agents/worktrees/vm-rename`）
フロー: `solo-dev-cycle` + 独立レビューエージェント（`code-reviewer`）→ `github-pr`（マージまで）

## 段階 1: 計画

### 要件・設計判断

- Discord スラッシュコマンド `/rename <vm> <new_name>`（および対応する CLI `mlgatectl rename <vm> <new_name>`）を追加し、利用者が自分の VM の名称を変更できるようにする。
- **対象状態**: 未破棄のすべての VM（`create_queued` / `running` / `stopped` / `start_queued`）。`destroyed` は `NotFoundError` 扱い（既存 VM ユースケースと統一）。
  - `create_queued`: Proxmox 上に VM が存在しないため、SQLite レジストリと監査イベントのみ更新（キュー引き当て時に新名称で `create_vm` される）。
  - `stopped` / `start_queued`: Proxmox `PUT /nodes/{node}/qemu/{vmid}/config` (`{"name": new_name}`) で VM 名を更新し、SQLite レジストリを更新。
  - `running`: 上記に加えて `sync_prometheus_targets(registry, metrics)` を呼び、`ml_vm` の `vm` ラベルを最新化。
- **権限**: 所有者本人のみ（`require_actor_user` + `vm.user_id != user.id` で `PermissionDeniedError`）。`/start`・`/extend`・`/clone`・`/desktop` と同じ権限モデル。
- **名称正規化・検証**:
  - `new_name.strip()` が空の場合は `ValidationError`（連番フォールバックはさせない）。
  - `normalize_vm_name(user.username, new_name, existing_names)` で `<username>-<slug>` 形式へ正規化・形式検証（既存 `/request`・`/clone` と統一）。
  - 正規化後の名前が現在の `vm.name` と同一なら `ValidationError`。
  - 他の未破棄 VM と重複するなら `ConflictError`。
- **ロールバック**: Proxmox 側の `rename_vm` 成功後に SQLite `update_vm` が例外を出した場合は、ベストエフォートで Proxmox 側を旧名称へ戻してから再送出する。
- **通知と監査**:
  - Discord 返信は ephemeral のみ（`/clone` と同じく GPU 枠の変動がないため `#ml-activity`・`#ml-admin`・DM には投稿しない）。
  - `events` テーブルに `kind="vm_renamed"`, `payload={"old_name": old_name, "new_name": updated.name}` を記録する。
- **ゲスト OS 内 hostname の扱い**: Proxmox の `PUT .../config` (`name`) のみ更新する（オンライン変更可・Cloud-Init 反映・QGA 障害に引きずられない）。

### 公開インターフェース（シグネチャレベル）

1. `src/mlgate_core/types.py`
   ```python
   @dataclass(frozen=True, slots=True)
   class RenameVmResult:
       """Outcome of ``rename_vm``."""

       vm: Vm
       old_name: str
       new_name: str
   ```
2. `src/mlgate_core/ports.py`
   - `Registry.update_vm(...)` に `name: str | UnsetType = UNSET` を追加。
   - `Hypervisor.rename_vm(self, node: Node, *, vmid: int, new_name: str) -> None` を追加。
3. `src/mlgate_core/usecases/vms.py`（および `usecases/__init__.py` に re-export）
   ```python
   async def rename_vm(
       actor: Actor,
       vm_name: str,
       new_name: str,
       *,
       registry: Registry,
       hypervisor: Hypervisor,
       metrics: MetricsClient,
       clock: Clock,
   ) -> RenameVmResult: ...
   ```
4. `src/mlgate_core/render.py`
   ```python
   def render_rename_vm_reply(
       result: RenameVmResult, *, env_tag: str = ""
   ) -> DiscordMessage: ...
   ```
5. `src/mlgate_adapters/sqlite/registry.py`
   - `SqliteRegistry.update_vm(...)` に `name: str | UnsetType = UNSET` を追加し、`UPDATE vms SET name = ?, ...` に反映。
6. `src/mlgate_adapters/proxmox/client.py`
   - `HttpxProxmoxHypervisor.rename_vm(self, node: Node, *, vmid: int, new_name: str) -> None`: `PUT /nodes/{node.name}/qemu/{vmid}/config` (`json_body={"name": new_name}`) + `_wait_if_upid`。
7. `src/mlgate_adapters/discord/commands.py`
   - `/rename` コマンド（引数: `vm: str`, `new_name: str`）と `vm` の autocomplete（所有者の未破棄 VM 全状態、`allow_admin_all=False`）。`_run_ephemeral(..., locked=True)` で実行。
8. `src/mlgate_adapters/cli/app.py`
   - `mlgatectl rename <vm> <new_name>` サブコマンドを追加。

### テスト観点

- **コアユースケース (`tests/mlgate_core/test_vms.py`)**:
  - `running` VM のリネーム: `<username>-` 省略時・明示時ともに正規化され、Proxmox `rename_vm` 呼び出し・SQLite 更新・Prometheus `sync_targets` 更新・`vm_renamed` イベント記録・通知（activity/admin/DM）なしを確認。リネーム後に旧名では `NotFoundError`、新名で検索・再操作できること。
  - `stopped` / `start_queued` VM のリネーム: Proxmox `rename_vm` は呼ばれるが Prometheus `sync_targets` は呼ばれないこと。
  - `create_queued` VM のリネーム: Proxmox `rename_vm` も Prometheus `sync_targets` も呼ばれず、後続の `dispatch_queue` が新名称で `create_vm` すること。
  - 異常系・境界値:
    - 未存在 VM / `destroyed` VM → `NotFoundError`
    - 他人の VM（一般ユーザーおよび `ml-admin`）→ `PermissionDeniedError`
    - 空文字・空白のみの `new_name`、不正文字・長さ超過 → `ValidationError`
    - 現在の名前と同一（省略形・フル名どちらも）→ `ValidationError`
    - 他の未破棄 VM（自分の別 VM・他人の VM）と重複 → `ConflictError`
    - `destroyed` VM と同じ名前へのリネームは許可されること
    - Proxmox `rename_vm` 失敗時は SQLite が旧名のまま維持されること
    - 配置済み VM のノード欠落時は `StateError`
- **SQLite (`tests/mlgate_adapters/sqlite/test_registry.py`)**:
  - `update_vm(..., name=...)` で名称更新でき、旧名では引けず新名で引けること、未破棄 VM との重複で `sqlite3.IntegrityError` になること。
- **Proxmox アダプタ (`tests/mlgate_adapters/proxmox/test_proxmox_client.py`)**:
  - `HttpxProxmoxHypervisor.rename_vm` が `PUT /nodes/{node}/qemu/{vmid}/config` に `{"name": new_name}` を送り、UPID 返却時に完了までポーリングすること。
- **Render (`tests/mlgate_core/test_render.py`)**:
  - `render_rename_vm_reply` が旧名・新名・状態・固定 IP を含み、`ephemeral=True` かつ `env_tag` が正しく付与されること。
- **Discord アダプタ (`tests/mlgate_adapters/discord/test_discord.py`)**:
  - `/rename` コマンドが登録され、`vm` autocomplete が自分の未破棄 VM のみを返すこと（他人の VM は管理者であっても候補に出ない、`destroyed` は出ない）。
  - 実行時に ephemeral 返信で新旧 VM 名が返り、エラー時（権限なし・重複など）も ephemeral エラーになること。
- **CLI アダプタ (`tests/mlgate_adapters/cli/test_cli.py`)**:
  - `mlgatectl rename <vm> <new_name>` が human / `--json` 両方で動作すること。

### リスクと確認事項

- `mlgate_core` の外部 I/O 非依存境界: 新規追加コードはすべて `mlgate_core` 標準ライブラリのみ。`tests/test_layers.py` で検証。
- `FakeHypervisor`（`tests/mlgate_core/conftest.py`）に `rename_vm` を追加し、サブクラス（`_LockCheckingHypervisor`, `_YieldingHypervisor`）も自然に継承する。
- 設計上の解釈分岐点（所有者のみ許可・全未破棄状態対象・Proxmox config 更新のみ・ephemeral 返信のみ）は既存コマンド（`/clone`・`/start`・`/extend`）と完全に一貫する推奨案を採用。

## 段階 2〜5: 実行記録とレビュー対応

### 段階 2（テスト実装）〜 段階 3（機能実装）
- 先行テストを書き、未実装エラー（red）を確認してから実装を実施。
- 計画外調整（テストのみ）: `discord.app_commands.Command` の autocomplete コールバック参照を `rename_cmd._params["vm"].autocomplete` に修正（discord.py の実構造に合わせた修正）。

### 段階 4（自己レビュー・独立レビューエージェント）
- 自己レビューおよび `code-reviewer` サブエージェント（`memory/agents/code-reviewer/vm-rename.md`）による独立レビューを実施。
- 指摘と対応:
  - **must-fix #1**（DB 更新失敗時の Proxmox ロールバックと配置済み VM のノード欠落時 `StateError` が未検証）: `tests/mlgate_core/test_vms.py` に `test_rename_rolls_back_hypervisor_on_db_failure_and_checks_node_state` を追加し、`rename_vm` の行カバレッジを 100% に到達させた。
  - **should-fix #1**（長さ超過・他ユーザー VM との衝突・`@pytest.mark.parametrize`）: 独立した `@pytest.mark.parametrize` テスト `test_rename_rejects_invalid_and_identical_names`（長さ超過 `"a" * 36` 含む）と、別ユーザー `alice-bob` とのクロスユーザー衝突検証を追加。
  - **should-fix #2**（`CHANGELOG.md`・仕様書・ガイドの更新）: 段階 5 で一括更新。
  - **nit #1**（`record_event` と `sync_prometheus_targets` の順序）: `registry.record_event(...)` を `registry.update_vm(...)` 直後に移動し、Prometheus 同期の一時障害時にも監査ログが残るように改善。
  - **nit #2**（CLI テストの `mutation_lock` 検証）: `_LockCheckingHypervisor.rename_vm` を追加し、`test_rename_vm_cli_human_json_and_mutation_lock` で `mutation_lock` 取得も検証。
  - **nit #3**（Proxmox `PUT .../config` の同期 `null` 応答）: `test_rename_vm_updates_config_name_and_waits_for_upid` に `{"data": null}` でタスクポーリングしない検証を追加。

### 段階 5（ドキュメント）
- `CHANGELOG.md`、`docs/discord-readme.md`、`docs/user-guide.md`、`specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`specs/12_user_guide.md` を現状コードに合わせて同期。
