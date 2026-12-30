# restart-vm 開発記録

## 段階 1: 計画

### 背景・目的
- Discord スラッシュコマンドに `/restart` が存在しなかった。
- `/shutdown` → `/start` の 2 手順では一時的に GPU 枠を解放してしまうため、予約待ちキューがあると直後に自分の枠を奪われてしまう。また、ゲスト内 `sudo reboot` では QEMU プロセスが再起動されず `cpu: host` 等の Proxmox 側 VM 設定変更が反映されない（SSH 不能時の復旧にも使えない）。
- そのため、稼働中（`running`）の VM について現在の割り当て（ノード・Flavor・GPU・固定 IP・`expires_at`）を手放さず原子的にコールド再起動（`shutdown_vm` → `start_vm` → `configure_guest` → `desktop` なら `setup_desktop`）する `restart_vm`・Discord `/restart <vm>`・CLI `mlgatectl restart <vm>` を追加する。

### 公開インターフェース・契約
- `src/mlgate_core/types.py`:
  - `RestartVmResult(vm: Vm, desktop_credentials: DesktopCredentials | None = None, dm_blocked: bool = False)`
- `src/mlgate_core/usecases/vms.py`（`mlgate_core.usecases` から再 export）:
  - `async def restart_vm(actor: Actor, vm_name: str, *, registry: Registry, hypervisor: Hypervisor, smb: SmbGateway, tailscale: TailscaleClient, metrics: MetricsClient, notifier: Notifier, clock: Clock, config: CoreConfig | None = None) -> RestartVmResult`
  - 権限: 本人（Tailscale 招待完了ガード適用、`command="/restart"`）または `ml-admin`（他人の VM も可、代理時は `#admin` に監査ログ）。
  - 前提検証（停止前にすべて実施）: VM 存在・`state == "running"`・ノード `active` かつ非 `maintenance`・Flavor 有効・GPU 割り当て解決・SMB シークレット取得。
  - 実行: `hypervisor.shutdown_vm` → `hypervisor.start_vm` → `hypervisor.configure_guest(regenerate_identity=False, ...)` → `desktop` なら `hypervisor.setup_desktop`（所有者へ DM、DM 不可時は本人のみ ephemeral 救済、管理者代理時は `desktop_credentials=None` かつ `dm_blocked=True`）。
  - 障害ロールバック: `shutdown_vm` 完了後に起動・ゲスト構成が失敗した場合、`started_on_hypervisor` なら best-effort 停止し、レジストリを `stopped`（`assigned_gpus=None`, `started_at=None`, `expires_at=None`, `expiring_notified=False`）へ更新、`clear_vm_power_limit_state`、Tailscale ACL / Prometheus ターゲット同期を行って実態と整合させてから例外を再送出する。
  - 通知・監査: `#activity` (`vm_restarted`)、管理者代理時 `#admin` (`admin_vm_restarted`)、`events` に `kind="vm_restarted"`。
- `src/mlgate_core/render.py`:
  - `render_restart_vm_reply(result: RestartVmResult, *, env_tag: str = "") -> DiscordMessage`
  - `render_activity_vm_restarted(vm: Vm, username: str, *, env_tag: str = "") -> DiscordMessage`
  - `render_admin_vm_restarted_by_admin(vm_name: str, owner_username: str, admin_name: str, *, env_tag: str = "") -> DiscordMessage`
- `src/mlgate_adapters/discord/commands.py`:
  - `/restart <vm>` コマンド（ephemeral, `locked=True`, `command="/restart"`）
  - `vm` autocomplete: `states=frozenset({"running"})`, `allow_admin_all=True`（plain ID 値のみ）
- `src/mlgate_adapters/cli/app.py`:
  - `mlgatectl restart <vm>`（`mutation_lock` 取得、人間向け出力 & `--json` 対応）
- 設計境界: `src/mlgate_core/` の外部 I/O 非依存を厳守。

### テスト観点（段階 2）
1. `tests/mlgate_core/test_vms.py`:
   - 稼働中 VM の原子的再起動（`shutdown_vm` → `start_vm` → `configure_guest`、同一 GPU・`expires_at` 維持、予約キューに枠を奪われない、`#activity` 通知・`vm_restarted` イベント）
   - `desktop` VM の再起動（`setup_desktop`・所有者 DM 送信・DM ブロック時の本人救済と管理者代理時のパスワード非露出）
   - 権限（管理者の代理再起動と `#admin` 監査ログ、一般利用者の他人 VM 拒否）
   - 状態検証（`stopped` / `start_queued` / メンテナンス中ノードは停止前に `StateError`）
   - `shutdown_vm` 後の起動／ゲスト構成失敗時のロールバック（`stopped` 更新・GPU 解放・ACL/Prometheus 同期）
2. `tests/mlgate_core/test_users.py`:
   - Tailscale 招待未完了ガード一覧テストに `/restart` を追加
3. `tests/mlgate_core/test_render.py`:
   - `render_restart_vm_reply`（通常・本人 DM 不可・代理 DM 不可）と activity / admin レンダラーの検証
4. `tests/mlgate_adapters/discord/test_discord.py`:
   - `/restart` コマンド登録・autocomplete（`running` のみ、admin は全ユーザー、plain ID 値）・実行結果検証
5. `tests/mlgate_adapters/cli/test_cli.py`:
   - `mlgatectl restart <vm>` の人間向け・JSON 出力と `mutation_lock` 取得検証

### 実装・ドキュメントステップ
- 段階 2: 上記テストを実装し、対象テストで期待どおりの失敗（red）を確認。
- 段階 3: コア（`types.py` / `usecases/vms.py` / `usecases/__init__.py` / `render.py`）→ アダプタ（`discord/commands.py` / `cli/app.py`）を実装し `just run` を green にする。
- 段階 4: `git diff main` を通読して自己レビュー・整理。
- 段階 5: `specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`specs/12_user_guide.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md` を同期し最終 `just run`。

## 段階 2〜5: テスト・実装・自己レビュー・ドキュメント結果

- 段階 2（テスト実装）: `tests/mlgate_core/test_vms.py`（`TestRestartVm`）、`tests/mlgate_core/test_users.py`（Tailscale 招待ガード一覧）、`tests/mlgate_core/test_render.py`（`TestRenderRestartVm`）、`tests/mlgate_adapters/discord/test_discord.py`（`/restart` コマンドと autocomplete）、`tests/mlgate_adapters/cli/test_cli.py`（`mlgatectl restart`）を追加し、実装前の red を確認。
- 段階 3（機能実装）: `src/mlgate_core/types.py`、`src/mlgate_core/render.py`、`src/mlgate_core/usecases/vms.py`、`src/mlgate_core/usecases/__init__.py`、`src/mlgate_adapters/discord/commands.py`、`src/mlgate_adapters/cli/app.py` を実装。テスト側で既存 fixture / dataclass のシグネチャ差異（`DesktopCredentials`、`FakeClock.advance`、`FakeHypervisor.fail_methods`、`FakeTailscaleClient.acl_syncs`）のみ修正し、`just run`（pre-commit 全項目・pytest 636 passed・pyright 0 errors）通過。
- 段階 4（リファクタリング・自己レビュー）: `git diff main -- src/` を通読。設計境界（`mlgate_core` の外部 I/O 非依存）・ロールバック整合性・管理者代理時の `desktop` 一時パスワード非露出・カプセル化（`_resolve_restart_gpu_slice`）に問題なし。整理点なし。
- 段階 5（ドキュメント）: `specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`specs/12_user_guide.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md` を更新。
