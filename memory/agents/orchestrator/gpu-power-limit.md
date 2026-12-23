# GPU 電力制限の自動適用・監視リセット & `raw` イメージ廃止

日付: 2026-12-23
ブランチ: `feature/2026-12-23/gpu-power-limit`

## 段階 1: 計画

### 要件

1. 物理ノードの電源容量超過を防ぐため、全 VM に対して GPU 電力制限（Power Limit）を自動適用する。
2. 電力制限の正本は `machines.yaml` とし、`gpu_types.<name>.power_limit_watts`（既定値）と `nodes.<name>.power_limit_watts`（ノード別・GPU 種別ごとの上書き）で宣言する。
3. VM 起動時だけでなく、`ml-gate`（ホスト外側）の定期処理（1 分周期）で QEMU Guest Agent 経由の監視・自動リセットを行い、制限値が変更されていたり改ざん・監視失敗が起きた場合に警告メッセージ（`#ml-alerts` および変更リセット時は所有者 DM）を送信する。
4. GPU ドライバや自動適用スクリプトが入らない `raw` イメージ（VMID `9000` / `tpl-ubuntu-raw`）を廃止し、`default` / `desktop` の 2 種別に統一する（0.x のため互換シムは残さない）。

### 公開インターフェース・契約

1. `src/mlgate_core/machines.py`
   - `GpuTypeDef.power_limit_watts: int | None = None`
   - `NodeDef.power_limit_watts: dict[str, int] = field(default_factory=dict)`
   - `parse_machines_data` / `MachinesConfig.to_dict()` で上記フィールドを検証・シリアライズ
   - `resolve_gpu_power_limits(node: Node, gpu_types: Mapping[str, GpuTypeDef], flavor: FlavorDef) -> dict[str, int]`
2. `src/mlgate_core/types.py`
   - `type VmImage = Literal["default", "desktop"]`
   - `Node.power_limit_watts: dict[str, int] = field(default_factory=dict)`
   - `GpuPowerLimitEntry(index, name, target_watts, previous_watts, applied_watts, changed, reset_ok, error=None)`
   - `GpuPowerLimitCheckResult(gpus=(), config_tampered=False)`
   - `Periodic1mResult` に `power_limits_checked: int = 0`, `power_limits_reset: int = 0`, `power_limit_warnings: int = 0` を追加
3. `src/mlgate_core/ports.py`
   - `Hypervisor.configure_guest(..., gpu_power_limits: Mapping[str, int] | None = None) -> None`
   - `Hypervisor.enforce_gpu_power_limits(node: Node, *, vmid: int, gpu_power_limits: Mapping[str, int]) -> GpuPowerLimitCheckResult`
4. `src/mlgate_core/render.py`
   - `render_gpu_power_limit_reset_alert(vm: Vm, owner_username: str, result: GpuPowerLimitCheckResult, *, env_tag: str = "") -> DiscordMessage`
   - `render_gpu_power_limit_reset_dm(vm: Vm, result: GpuPowerLimitCheckResult, *, env_tag: str = "") -> DiscordMessage`
   - `render_gpu_power_limit_check_failed_alert(vm: Vm, owner_username: str, error: str, *, env_tag: str = "") -> DiscordMessage`
5. ゲストスクリプト・テンプレート（`provision/node_onboard/`）
   - `mlgate-gpu-power-limit.sh`（`/usr/local/sbin/mlgate-gpu-power-limit`）:
     - `--apply`: `/etc/mlgate/power-limit.json` を読み込み全 GPU へ適用
     - `--enforce --json-stdin`: `{"limits": {"<gpu_type>": <watts>}}` を stdin から受け取り、設定更新・現在値読み取り・逸脱検知・リセットを行い JSON を stdout 出力
     - NVIDIA: `nvidia-smi -pm 1` + `nvidia-smi -i <idx> -pl <W>`（`nvidia-persistenced` 有効化）
     - AMD: `amd-smi set --gpu <idx> --power-cap <W>` / `rocm-smi -d <idx> --setpoweroverdrive <W>` / sysfs `power1_cap`（µW）
   - `mlgate-gpu-power-limit.service`: VM 内 `reboot` 時の自動適用用 systemd oneshot サービス
   - `mlgate-guest-init.sh`: `gpu_power_limits` を受け取って `/etc/mlgate/power-limit.json` 書き出し＋即時適用、`raw` 分岐削除
   - `mlgate-gpu-metrics.sh`: `mlgate_gpu_power_limit_watts` と `mlgate_gpu_power_limit_target_watts` を出力
   - `templates.py`: `_RAW_TEMPLATE`（9000）廃止、`mlgate-gpu-power-limit` と `mlgate-gpu-power-limit.service` を全テンプレートへ組み込み、NVIDIA テンプレートで `nvidia-persistenced` 有効化

### 実装ステップ

1. テスト実装（`tests/` のみ編集、red 確認）
2. 機能実装（`src/`, `provision/`, `machines.yaml`, `alerts/`, `e2e/`）→ `just run` green
3. 自己レビュー・リファクタリング → `code-reviewer` 起動・指摘対応 → `just run` green
4. ドキュメント同期（`specs/`, `docs/`, `memory/`, `CHANGELOG.md`）→ `just run` green
5. コミット・push・PR 作成

### テスト観点

- `machines.yaml` パース: `gpu_types.*.power_limit_watts` と `nodes.*.power_limit_watts` の正常系・不正値（0/負/bool/未定義 GPU/ノード非搭載 GPU）・JSON 往復・`resolve_gpu_power_limits` の優先順位（ノード上書き > GPU 種別既定 > なし）
- SQLite `Registry`: `Node.power_limit_watts` の保存・復元、既存 `spec_json`（キーなし）の後方読込、`sync_machines_from_yaml` の差分検知
- `raw` イメージ廃止: `request_vm(..., image="raw")` 拒否、`resolve_template_vmid`、CLI `--image raw` 拒否、`select_required_templates` が `9000` を含まない、`mlgate-guest-init.sh` が `raw` を拒否
- VM ライフサイクル: `request_vm` / `start_vm` / `dispatch_queue` が `configure_guest` に解決済み `gpu_power_limits` を渡す
- 定期監視 (`run_1m_tasks`):
  - 正常時（変更なし）: 警告なし、復旧時失敗フラグクリア
  - 電力制限変更検知・リセット成功: `power_limits_reset` / `power_limit_warnings` 加算、`#ml-alerts` 警告 + 所有者 DM + 監査イベント記録
  - リセット失敗 (`reset_ok=False`) / QGA 例外: `#ml-alerts` 警告（連続失敗時のスパム抑止）
  - 制限未設定の VM はスキップ
- `render`: 警告アラート・所有者 DM・チェック失敗アラートのスナップショット
- `HttpxProxmoxHypervisor`: `configure_guest` ペイロードの `gpu_power_limits`、`enforce_gpu_power_limits` の QGA 呼び出しと JSON パース・エラー処理
- `provision/node_onboard`: テンプレート構築（`raw` なし、`mlgate-gpu-power-limit` + service + `nvidia-persistenced`）、`mlgate-gpu-power-limit.sh` 実スクリプトの偽 `nvidia-smi` / 偽 `rocm-smi` を使った動作・変更検知・設定ファイル更新・改ざん検知の検証

### リスク・判断メモ

- `enforce_gpu_power_limits` は 1 分周期で全 running VM に走るため、`HttpxProxmoxHypervisor` では QGA ping 120s 待機を挟まず短いタイムアウト（例: 15s）で `_qga_exec` を直接呼び、QGA 停止 VM が他ノード・他タスクをブロックしないようにする。
- 管理者が `machines.yaml` の制限値を変更した直後に「ユーザーが改ざんした」と誤報しないよう、`mlgate-gpu-power-limit.sh` は `/etc/mlgate/power-limit.json` に保存された前回目標値と比較し、設定更新（前回目標 != 新目標）かつ現在値が前回目標どおりだった場合は `changed=False` として静かに新目標を適用する。

## 段階 4: 自己レビューとリファクタリング

- ゲスト内の `/etc/mlgate/power-limit.json` と GPU 上限値の両方を同時に改ざんされた場合、ゲスト側ファイル比較だけでは「管理者の設定変更」と誤認するリスクを発見。
  - 対応: 管理者の設定変更判定をホスト外側（`ml-gate` の `bot_state` `power_limit_target:<vm_id>`）へ移し、ゲストスクリプトは渡された目標値との差分を無条件に報告するシンプルな設計へ変更。
- GPU が 0 基しか検出されない場合に正常終了してしまうエッジケースを発見。
  - 対応: `mlgate-gpu-power-limit.sh` の `--apply` / `--enforce` 双方で `not gpus` のとき非 0 終了し、`ml-gate` が警告を出せるように修正。
- `run_1m_tasks` のネストを浅く保つため `_enforce_vm_gpu_power_limit` へ切り出し、`shutdown_vm` / `destroy_vm` でも `bot_state` の per-VM 電力制限追跡キーをクリアするよう統一。

## レビューエージェント (`code-reviewer`) のレビューと対応

- 初回レビュー (`request-changes`): must-fix 5 件・should-fix 6 件・nit 2 件をすべて修正。
  - 異種 GPU 解決のコンパクト正規化＋トークン一致スコアリング
  - `enforce_gpu_power_limits` / `periodic.py` のフェイルクローズ検証（空出力・空 `gpus`・枚数不足・`applied_watts` 範囲外・必須フィールド欠落）
  - 警告メッセージの `suppress_mentions=True`・サニタイズ・長さ制限
  - AMD sysfs カードの vendor `0x1002` フィルタ解決、`amd-smi` 非 0 終了のエラー化、`rocm-smi --autorespond YES`
  - 初回導入時の静かな適用と管理者変更中改ざん検知、`users.py` 状態クリア、`mlgate-guest-init.sh` スクリプト欠損時エラー化＆未設定時ファイル削除、`fail_key` の障害種別分離
- 再レビュー (`approve`): 追加の軽微指摘 2 件（AMD テストの `PATH` 完全隔離、`_validate_power_limit_result` の厳密型化）も反映済み。

## 段階 5: ドキュメント同期

- `specs/01_resources.md`, `specs/03_vm_templates.md`, `specs/04_status_spec.md`, `specs/10_machine_onboarding.md`, `specs/12_user_guide.md`
- `docs/user-guide.md`, `docs/discord-readme.md`, `docs/operator-setup.md`, `docs/os-install.md`
- `memory/project_specs_overview.md`, `CHANGELOG.md`
