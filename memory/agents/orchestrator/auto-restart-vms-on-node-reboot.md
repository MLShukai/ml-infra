# 物理ノード電源断後の稼働中 VM 自動再起動

作成日: 2026-12-30 / フロー: `solo-dev-cycle`（worktree: `.agents/worktrees/auto-restart-vms-on-node-reboot`）

## 段階 1: 計画

### 要件

物理マシン（Proxmox VE ノード）が電源断などで落ちた後、復帰したときに「電源断時点で動作していた（`running` だった）VM」も自動的に再起動する。

### 設計方針とトレードオフ

- **採用方式**: `ml-gate` コントロールプレーンの 1 分定期処理（`run_1m_tasks`）が、Proxmox VE API（`GET /nodes/{node}/status`）の `uptime` から物理ノードの起動時刻を算出し、電源断前に稼働していた未期限切れ VM を正規の起動フロー（`start_vm` → `configure_guest` → `desktop` 時は `setup_desktop(reset_password=False)`）で自動再起動する。Proxmox 側の `onboot` 設定は既定（`0`）のまま維持する。
- **Proxmox `onboot=1` を採用しない理由**:
  1. ノード復帰直後に `pve-guests.service` が VM を起動し終える前に `run_1m_tasks` が `get_vm_status == "stopped"` を見ると、`guest_poweroff` 誤認→DB `stopped`（GPU 解放済み）＋Proxmox `running`（GPU 占有中）のスプリットブレインや `VM is locked` 競合が起きる。
  2. ゲスト内 `sudo poweroff` 後に Proxmox 側へ `onboot=0` を戻し損ねると、停止済み VM が次回ノード再起動時に勝手に起動する。
  3. 停電中に期限切れになった VM が無駄にフル起動されてしまう。
  4. 既存稼働中 VM にはバックフィルなしでは効かず、復旧通知（所有者 DM・`#activity`・失敗時 `#alerts`）やゲスト再構成も一貫して行えない。
- **トレードオフ**:
  - `ml-gate` 自体が完全故障して起動しない状態では Proxmox ノード単独で VM は自動起動しない（ただし `ml-gate` が Tailscale Subnet Router を兼ねているため、停止中は外部から VM へ接続不可）。
  - 起動タイミングはノード復帰から最大 1 分（`interval_1m`）後。

### 推奨案で進める設計判断

1. **ノード再起動の判別（ステートレス＋誤差許容）**:
   - `status == "stopped"` の `running` VM が見つかったときだけ、ノードあたり最大 1 回 `hypervisor.get_node_uptime(node)` を遅延取得する（平常時は追加 API 呼び出し 0 回）。
   - `node_boot_at = now - timedelta(seconds=uptime_s)` と、VM の直近起動時刻 `active_since = max(vm.started_at, last_recovered_at)` を比較し、`node_boot_at > active_since + timedelta(seconds=5)` のとき「VM 起動後にノードが再起動した」と判定する。
   - `ml-gate` 自身も同時に停電して再起動した場合でも、SQLite の `vm.started_at` と `bot_state`（`vm_auto_restart_at:{vm_id}`）が永続化されているため正確に検知できる。
   - 自動再起動成功時および手動 `/restart` 成功時に `vm_auto_restart_at:{vm_id}` を `now` に更新し、VM 停止・破棄時にクリアすることで、復旧後に利用者がゲスト内で `sudo poweroff` しても無限再起動ループに陥らない。
2. **期限切れ VM**: `run_1m_tasks` のステップ 2（期限切れ処理）が先に実行されるため、停電中に `expires_at <= now` になった VM は再起動せず `stopped`・GPU 解放・予約キュー引き当てする。
3. **メンテナンス中ノード（`node.maintenance == True`）**: 保守中の意図的な再起動で VM が勝手に立ち上がらないよう自動再起動を保留し、かつ誤って `guest_poweroff` に落とさず `running` 状態を維持する。メンテナンス解除後に自動復旧する。`retiring` ノードは既存 VM 維持のため自動再起動を許可する。
4. **一時失敗時のリトライと通知 dedup**:
   - 停電復帰直後の NAS（`ml-smb`）遅延起動や一時的な QGA 失敗に備え、失敗しても DB 上は `running` を維持して次回 1m tick で再試行する（`start_vm` 後に `configure_guest` / `setup_desktop` が失敗した場合は `shutdown_vm` でクリーン停止へ戻す）。
   - `#alerts` 通知は `bot_state`（`vm_auto_restart_fail:{vm_id}`）で 1 回に重複排除し、復旧成功・停止・破棄時にクリアする。
5. **削除予定・削除済みユーザーの VM**: 自動再起動せず通常の停止同期へ流す。

### 公開インターフェース変更

- `src/mlgate_core/ports.py`: `Hypervisor.get_node_uptime(self, node: Node) -> int | None`
- `src/mlgate_adapters/proxmox/client.py`: `HttpxProxmoxHypervisor.get_node_uptime(self, node: Node) -> int | None`（`GET /nodes/{node.name}/status` の `data["uptime"]`）
- `src/mlgate_core/types.py`: `Periodic1mResult.node_reboot_restarted: int = 0`
- `src/mlgate_core/render.py`:
  - `render_node_reboot_restarted_dm(vm: Vm, *, env_tag: str = "") -> DiscordMessage`
  - `render_activity_vm_auto_restarted(vm: Vm, username: str, *, env_tag: str = "") -> DiscordMessage`
  - `render_admin_vm_auto_restart_failed(vm: Vm, owner_name: str, error: str, *, env_tag: str = "") -> DiscordMessage`
- `src/mlgate_core/usecases/_common.py`:
  - `vm_auto_restart_at_state_key`, `vm_auto_restart_fail_state_key`, `record_vm_auto_restart_at`, `clear_vm_auto_restart_state`
  - `ensure_smb_secret`, `resolve_vm_gpu_slice`（`vms.py` と `periodic.py` の重複排除用）
- `src/mlgate_adapters/cli/app.py`: `tick 1m` 出力に `restarted=<n>` を追加

### テスト観点

1. Proxmox アダプタ `get_node_uptime`: 正常値、`0`、欠損・bool・負値で `None`、HTTP エラー・非 Mapping で `ExternalServiceError`。
2. ノード再起動検知による自動再起動: `default` / `desktop`（パスワード維持・`display_gpu_index` 維持）、`expires_at` / `ip` / `assigned_gpus` 維持、所有者 DM（DM ブロック時フォールバック）・`#activity`・`vm_auto_restarted` イベント。
3. 停止中（`stopped`）・予約中（`start_queued`）VM は起動しないこと。
4. 同一ノード複数 VM で `get_node_uptime` は 1 回のみ呼ばれ、1 台失敗しても他 VM は復旧すること。
5. 停電中の期限切れ VM は再起動せず停止・解放されること。
6. ノード無再起動時の `stopped`（誤差 5 秒境界含む）は従来通り `guest_poweroff` になること。
7. 自動再起動後の `sudo poweroff` は無限再起動せず `guest_poweroff` になり、さらに 2 回目のノード再起動時は再復旧すること。
8. 手動 `/restart` 後の `sudo poweroff` も誤って自動再起動されないこと。
9. `maintenance=True` ノードでは保留され、解除後に自動再起動すること。
10. 自動再起動失敗時のロールバック（`configure_guest` 失敗時の `shutdown_vm`）、`running` 維持、`#alerts` dedup、次 tick での復旧とクリア。
11. `get_node_uptime` 通信失敗時に誤って `guest_poweroff` にしないこと、平常時（全 VM `running`）は `get_node_uptime` が呼ばれないこと。
12. `render_*` 関数の出力契約（`suppress_mentions=True`、`env_tag` 含む）。

## 段階 2: テスト実装

以下 5 ファイルに仕様テストを追加し、実装前に全件が期待どおり red（失敗）になることを確認した。

- `tests/mlgate_core/conftest.py`: `FakeHypervisor` に `node_uptimes` と `get_node_uptime` を追加
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`: `get_node_uptime` の正常値・境界値・エラー契約テスト（8 ケース）
- `tests/mlgate_core/test_periodic.py`: `TestPeriodic1mNodeRebootAutoRestart`（自動再起動・非稼働 VM 除外・`desktop` パスワード維持・2 回目電源断と復旧後 `sudo poweroff`・5 秒誤差許容・停電中期限切れ・メンテナンス保留＆解除・失敗ロールバック＆兄弟 VM 隔離＆dedup＆リトライ・`uptime` 取得失敗）
- `tests/mlgate_core/test_render.py`: 新規 `render_*` 3 関数の出力・`suppress_mentions`・`env_tag`・長文切り詰め契約テスト
- `tests/mlgate_core/test_vms.py`: 手動 `/restart` 後の `sudo poweroff` がノード再起動と誤認されないことの結合テスト

## 段階 3: 機能実装

計画どおり以下を実装し、`just run`（pre-commit・653 passed・pyright 0 errors）が green になった。

- `src/mlgate_core/ports.py`: `Hypervisor.get_node_uptime`
- `src/mlgate_adapters/proxmox/client.py`: `HttpxProxmoxHypervisor.get_node_uptime`
- `src/mlgate_core/types.py`: `Periodic1mResult.node_reboot_restarted`
- `src/mlgate_core/render.py`: `render_node_reboot_restarted_dm`, `render_activity_vm_auto_restarted`, `render_admin_vm_auto_restart_failed`
- `src/mlgate_core/usecases/_common.py`: 自動再起動状態キー・記録／クリア関数、`ensure_smb_secret`・`resolve_vm_gpu_slice`・`resolve_shutdown_timeout_s` 共有ヘルパー
- `src/mlgate_core/usecases/periodic.py`: 遅延 `get_node_uptime` 取得、ノード再起動判定（5 秒許容）、自動再起動・ロールバック・dedup・通知・イベント記録
- `src/mlgate_core/usecases/vms.py` / `users.py`: 共有ヘルパー統合、`/restart` 成功時の時刻記録、停止・破棄・開始時の状態クリア
- `src/mlgate_adapters/cli/app.py`: `tick 1m` 出力に `restarted=<n>` を追加

## 段階 4: リファクタリング・自己レビュー

- `git diff src/` を通しで読み、計画との突き合わせおよび設計境界（`mlgate_core` の外部 I/O 非依存、`_` prefix カプセル化、秘密情報隔離、公開 IF テスト）を確認した。
- 指摘 1 件: `run_1m_tasks` 内の `node_boot_at` ローカル変数が `node_uptime_s` と二重の `None` チェックになっていたため、呼び出し時に `now - timedelta(seconds=node_uptime_s)` を渡す形に簡素化した。
- その他、要求範囲外の無関係な変更・仕様欠陥なし。

## 段階 5: ドキュメント

- `CHANGELOG.md`（`## [Unreleased]` → `### Added`）、`specs/02_user_management_spec.md` §7、`specs/05_discord_spec.md` §4 を現状コードと同期した。
