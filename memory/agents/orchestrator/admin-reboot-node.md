# 管理者による PVE ノード再起動コマンド（`/reboot` / `mlgatectl node reboot`）

## 段階 1: 計画

### 要件

- 管理者（`ml-admin`）のみが物理 Proxmox VE ノードを再起動するコマンドを実行できるようにする。
- 一般ユーザー（`ml-user` のみ）・ロールなし・削除予定/削除済み管理者は実行不可とする。

### 設計判断と根拠

1. **コマンド名と確認 UI**
   - Discord: `/reboot <node>`（トップレベル、60 秒有効の `ConfirmView` 付き、`ac_reboot_node` autocomplete は管理者のみ）。
     - 理由: VM 再起動 `/restart <vm>` と区別しやすく、`/maintenance`・`/delete`・`/restore` のトップレベル管理者コマンド構成や Proxmox API (`command=reboot`) と一貫する。影響範囲が大きい操作のため `/destroy`・`/delete` と同じく 60 秒の確認ボタンを挟む。
   - CLI: `mlgatectl node reboot <node> [-y|--yes]`（`_require_cli_admin` + `_confirm_destructive`）。
     - 理由: 既存のノード運用サブコマンド群（`node sync|onboard|unlock-install|retire|rebuild-templates|wipe-extra`）と統一するため。
2. **許可するノード状態**
   - `active`（メンテナンス ON/OFF いずれも可）および `retiring` のみ許可し、`pending_install` / `installing` / `onboarding` / `retired` は `StateError` で拒否する。
   - 理由: API トークン未発行・オンボード進行中・退役済みのノードへの誤操作を防ぐ一方、メンテナンス中の保守再起動や退役待ちノードの復旧は許可する必要があるため。
3. **稼働中 VM の扱い**
   - Proxmox API `POST /nodes/{node}/status` (`{"command": "reboot"}`) を実行し、レジストリ上の `running` VM 状態（GPU 割り当て・IP・`expires_at`）は維持する。
   - 理由: Proxmox VE が再起動時にゲストへシャットダウンを送り、ノード復旧後は既存の 1 分定期処理（PR #78）が稼働中だった VM を GPU・期限保持のまま自動再起動する。また GPU ハングや QGA 不応答の障害時にも事前 `shutdown_vm` の失敗でノード再起動が詰まらない。
   - 影響を受ける `running` VM の所有者には `send_background_dm` で再起動通知を送り、`#activity` と `#admin` にも通知・監査イベント `node_reboot_requested` を記録する。
4. **Proxmox API 権限**
   - `provision/node_onboard/onboard.py` で `ml-gate@pam` に `Administrator` ロール、トークン `ml-gate@pam!ml-gate` に `--privsep 0` が付与済みのため、追加の権限変更なしで `POST /nodes/{node}/status` (`Sys.PowerMgmt`) を実行可能。

### 公開インターフェース

- `src/mlgate_core/ports.py`:
  - `Hypervisor.reboot_node(self, node: Node) -> None`
- `src/mlgate_core/types.py`:
  - `RebootNodeResult(node: Node, running_vms: tuple[str, ...] = (), notified_users: tuple[str, ...] = ())`
- `src/mlgate_core/usecases/nodes.py` & `src/mlgate_core/usecases/__init__.py`:
  - `async def reboot_node(actor: Actor, node_name: str, *, registry: Registry, hypervisor: Hypervisor, notifier: Notifier, clock: Clock, config: CoreConfig | None = None) -> RebootNodeResult`
- `src/mlgate_core/render.py`:
  - `render_reboot_node_reply(result: RebootNodeResult, *, env_tag: str = "") -> DiscordMessage`
  - `render_activity_node_reboot(node_name: str, actor_name: str, running_vms: Sequence[str] = (), *, env_tag: str = "") -> DiscordMessage`
  - `render_admin_node_reboot(node_name: str, actor_name: str, running_vms: Sequence[str] = (), *, env_tag: str = "") -> DiscordMessage`
  - `render_node_rebooting_dm(node_name: str, vm_names: Sequence[str], *, maintenance: bool = False, env_tag: str = "") -> DiscordMessage`
- `src/mlgate_adapters/proxmox/client.py`:
  - `HttpxProxmoxHypervisor.reboot_node(self, node: Node) -> None`
- `src/mlgate_adapters/discord/commands.py`:
  - `/reboot <node>` + `ac_reboot_node`
- `src/mlgate_adapters/cli/app.py`:
  - `mlgatectl node reboot <node> [-y|--yes]`

### テスト観点

1. コア (`test_pve_install_and_nodes.py`): 権限拒否（非管理者・ロールなし・削除予定管理者）、未登録ノード、対象外状態、正常系（稼働中 VM あり/なし、メンテナンス中、`retiring`）、重複なし所有者 DM、DB `running` 維持、イベント・通知、Hypervisor 失敗時の非通知/非記録。
2. レンダラ (`test_render.py`): reply / `#activity` / `#admin` / DM の各バリエーション（稼働中 VM あり/なし、メンテナンス中、`env_tag`、`ephemeral`、`suppress_mentions`）。
3. Proxmox アダプタ (`test_proxmox_client.py`): `POST /nodes/{node}/status` with `{"command": "reboot"}`、HTTP エラー・トークン欠如時 `ExternalServiceError`。
4. Discord アダプタ (`test_discord.py`): `/reboot` 非管理者拒否と `#alerts` 通知、対象外ノード拒否、管理者向け `ConfirmView` 表示→キャンセル/確定、`ac_reboot_node` の権限・状態フィルタ。
5. CLI アダプタ (`test_cli.py`): `mlgatectl node reboot` の管理者制限、`--json` 時の `--yes` 必須、対話キャンセル、`--yes` 成功と JSON 出力。

### リスクと緩和策

- 物理ノード再起動中は監視 (`NodeDown`) が発火し得るが、通常の再起動は数分で復旧する。
- 事前メンテナンスなしでの再起動は稼働中 VM の作業プロセスを終了させるため、確認画面と所有者 DM で明示する。

## 段階 2: テスト実装

- `tests/mlgate_core/conftest.py`（`FakeHypervisor.reboot_node`）および 5 つのテストファイル（`test_pve_install_and_nodes.py`, `test_render.py`, `test_proxmox_client.py`, `test_discord.py`, `test_cli.py`）に red テストを追加。
- 未実装状態での期待通りの失敗を確認（`ImportError` / `AttributeError` / `assert None is not None` / exit code 2）。

## 段階 3: 機能実装

- `src/mlgate_core/ports.py`・`types.py`・`render.py`・`usecases/nodes.py`・`usecases/__init__.py`、`src/mlgate_adapters/proxmox/client.py`・`discord/commands.py`・`cli/app.py` を実装。
- 計画外の判断: `REBOOTABLE_NODE_STATES: frozenset[NodeState] = frozenset({"active", "retiring"})` を `nodes.py` の公開定数として定義し、`commands.py` の確認前チェックと `ac_reboot_node` autocomplete で共有して二重定義を回避。
- テスト修正: `test_discord.py` で `_make_runtime()` の第 2 戻り値（`clock`）を誤って `hv` として受け取っていたため `runtime.hypervisor` 参照へ修正。
- `just run` 通過（pre-commit 全通過、pytest 667 passed / 10 skipped、pyright 0 errors）。

## 段階 4: リファクタリング・自己レビュー

- `git diff` を通しで確認。
- 仕様準拠・権限ガード（コア/Discord/CLI 全層で `ml-admin` 限定、autocomplete も非管理者に空）・境界値（`active`/`retiring` 限定、メンテナンス中許容、Hypervisor 失敗時はイベント・通知を出さない）・設計境界（`mlgate_core` の外部 I/O 非依存、`test_layers.py` 通過）・秘密情報と本番隔離・カプセル化・要求へのトレース性を検証。
- 読み直したが整理点なし。

## 段階 5: ドキュメント

- `specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`docs/operator-setup.md`、`CHANGELOG.md` を現状実装に同期。
