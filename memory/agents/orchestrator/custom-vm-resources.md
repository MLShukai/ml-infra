# 計画: CPU-only VM・カスタムリソース割り当て・`/change` コマンド

- ブランチ: `feature/2027-01-02/custom-vm-resources`
- Worktree: `.agents/worktrees/custom-vm-resources`
- 作成日: 2027-01-02

## 要件整理

1. **GPU を一切使わない CPU + メモリのみの VM（0 GPU VM）** を作成・運用できるようにする。
2. **Flavor は便利なプリセットとして維持しつつ、制限の範囲内で `vcpus` / `ram_gb` を自由にカスタマイズ**できるようにする（例: `3070-8` で GPU 8 枚を使いつつ vCPU 16 コア・RAM 半分にし、余剰 CPU/RAM を他ユーザーの前処理用 CPU-only VM 等に活用する）。
3. **VM の種類（Flavor）やリソース割り当て（`vcpus` / `ram_gb`）を変更する `/change` コマンド**を実装する（Discord `/change`・CLI `mlgatectl change`）。

## 設計判断と理由（推奨案）

| 項目 | 採用案 | 理由 |
|---|---|---|
| CPU-only VM の表現 | `machines.yaml` の Flavor 定義で `gpus: {}`（または省略）を許可し、`cpu-4` / `cpu-8` / `cpu-16` を追加 | 既存の Flavor 機構・`allow_flavors`・`/config` スコープ（`flavor:<name>`）に特別扱いなく統合できる |
| カスタム割り当てのデータモデル | `Vm` に `vcpus: int \| None = None`、`ram_gb: int \| None = None`（`None` は Flavor 既定値）を追加。実行時は `resolve_effective_flavor` で `FlavorDef` を合成 | `Hypervisor` ポートや Proxmox アダプタのシグネチャ変更が不要。SQLite は v2 マイグレーションで無破壊追加 |
| 制限の仕組み | 第 1 層: 物理ノード上限（`cpu_cores`, `ram_gb - host_reserved_ram_gb`）＋最小値 `>= 1`。第 2 層: `/config` の新キー `vm.max_vcpus` / `vm.max_ram_gb`（既定 `0`＝ノード上限、`global|flavor|node` スコープ対応） | 管理者がクラスタ全体・Flavor 別（例 `flavor:cpu-4`）・ノード別に柔軟に上限を制御可能 |
| CPU-only VM のテンプレート解決 | `resolve_template_vmid(..., node_gpus=node.gpus)` で、配置先ノードの搭載 GPU ベンダー用テンプレート（`9001` 等）を再利用 | 追加テンプレートビルド不要。同一ノード上で後から `/change`・`/start` で GPU 付きに切り替えてもドライバが揃っている |
| CPU-only VM の `image: desktop` | GPU 0 枚では仮想ディスプレイ（DRM コネクタ）が作れないため `default` のみ許可（`ValidationError`） | ノード未確定段階での明確なエラーにより起動失敗を防止 |
| Best-Fit 配置スコア | `(remaining_requested, len(remaining), remaining_vcpus, remaining_ram_gb, node.name)` | 0 GPU VM は空き GPU が少ない（＝GPU 使用中で CPU/RAM だけ余っている）ノードへ優先配置され、空き GPU ノードを温存する |
| 飢餓防止ブロック（FIFO） | `COMPUTE_RESOURCE_BLOCK_KEY = "*"` を追加。0 GPU 待機や「GPU は空きありだが CPU/RAM 不足で待機」時に `(node, "*")` をブロック | CPU/RAM 待ちの飢餓防止と `/extend` 競合判定を既存 `blocked_pairs` に統一 |
| `/change` の状態別動作 | `stopped`: 設定更新 / `create_queued`・`start_queued`: 設定更新＋`dispatch_queue` / `running`: 事前検証の上で枠を保持したままアトミックにコールド再起動（縮小時は余剰分で `dispatch_queue`、空き不足・予約競合時は稼働中 VM を止めず拒否） | 稼働中でも `/shutdown` せずに安全にリソース変更でき、余剰解放も即座に他ユーザーへ回る |
| `/change` の対象項目 | `flavor`, `vcpus`, `ram_gb`（`image` はテンプレート構成が異なるため対象外） | 既存 VM の OS 構成（GNOME/Sunshine 有無）と矛盾しない |
| `flavor` 指定時のカスタム値扱い | `flavor` 指定かつ `vcpus`/`ram_gb` 省略時は `None`（新 Flavor 既定値へリセット）。`flavor` 省略時は指定項目のみ上書きし他を維持 | `/change vm flavor:3070-8` で既定値リセット、`/change vm vcpus:16` で部分変更が直感的に行える |
| `allow_flavors` | 既存どおりノード許可 Flavor のホワイトリストとして厳密適用。`pve-4060-dual` の `[4060-2]` は現行維持（必要なら `machines.yaml` で追加可能） | 特定ノードへの相乗り禁止も表現でき、既存仕様・テストと整合 |

## 公開インターフェース（シグネチャ・契約）

- `mlgate_core.machines`:
  - `parse_machines_data(raw)`: `flavors.<name>.gpus` は省略または `{}` 可（`nodes.<name>.gpus` は引き続き 1 つ以上必須）
  - `resolve_effective_flavor(base: FlavorDef, *, vcpus: int | None = None, ram_gb: int | None = None) -> FlavorDef`
- `mlgate_core.types`:
  - `Vm(..., vcpus: int | None = None, ram_gb: int | None = None)`
  - `ChangeVmResult(vm, old_flavor, old_vcpus, old_ram_gb, effective_vcpus, effective_ram_gb, restarted=False, dispatched=(), desktop_credentials=None, dm_blocked=False)`
- `mlgate_core.validation`:
  - `CONFIG_SPECS["vm.max_vcpus"]` / `CONFIG_SPECS["vm.max_ram_gb"]`（`non_negative_int`, default `"0"`, scopes `global|flavor|node`）
- `mlgate_core.scheduler`:
  - `COMPUTE_RESOURCE_BLOCK_KEY = "*"`
  - `vm_effective_flavor(vm: Vm, flavors: Mapping[str, FlavorDef]) -> FlavorDef | None`
  - `is_node_blocked_for_flavor(node_name: str, flavor: FlavorDef, blocked_pairs: AbstractSet[tuple[str, str]]) -> bool`
  - `resolve_template_vmid(image, flavor, gpu_types, *, active_vmids=None, node_gpus=None) -> int`
- `mlgate_core.ports.Registry` & `mlgate_adapters.sqlite`:
  - `SCHEMA_VERSION = 2`（`vms.vcpus INTEGER`, `vms.ram_gb INTEGER`）
  - `create_vm(..., vcpus: int | None = None, ram_gb: int | None = None)`
  - `update_vm(..., vcpus: int | None | UnsetType = UNSET, ram_gb: int | None | UnsetType = UNSET)`
- `mlgate_core.usecases.vms`:
  - `request_vm(..., vcpus: int | None = None, ram_gb: int | None = None, ...)`
  - `start_vm(..., duration=None, flavor_name=None, vcpus: int | None = None, ram_gb: int | None = None, ...)`
  - `change_vm(actor, vm_name, *, flavor_name=None, vcpus=None, ram_gb=None, registry, hypervisor, smb, tailscale, metrics, notifier, clock, config=None) -> ChangeVmResult`
- `mlgate_core.render`:
  - `render_change_vm_reply(result: ChangeVmResult, *, env_tag: str = "") -> DiscordMessage`
  - `render_activity_vm_changed(vm, username, old_spec, new_spec, *, restarted: bool, env_tag: str = "") -> DiscordMessage`
- Discord / CLI:
  - Discord: `/request [vcpus] [ram_gb]`, `/start [vcpus] [ram_gb]`, `/change <vm> [flavor] [vcpus] [ram_gb]`
  - CLI: `mlgatectl request [--vcpus N] [--ram-gb N]`, `mlgatectl start [--vcpus N] [--ram-gb N]`, `mlgatectl change <vm> [--flavor FLAVOR] [--vcpus N] [--ram-gb N]`

## テスト観点

1. `machines.py`: 0 GPU Flavor パース・JSON 往復・`resolve_effective_flavor`・`resolve_gpu_power_limits`・`flavor_total_vram_gb`
2. `validation.py`: `vm.max_vcpus` / `vm.max_ram_gb` の検証とスコープ解決
3. `scheduler.py`: カスタム vCPU/RAM 集計、0 GPU Best-Fit（GPU 満杯の余剰ノード優先）、0 GPU / CPU-RAM 不足の飢餓防止ブロック、`resolve_template_vmid` の 0 GPU 解決
4. `sqlite`: v1→v2 冪等マイグレーション、`vcpus` / `ram_gb` 永続化・クリア
5. `usecases/vms.py`: 0 GPU VM のライフサイクル、`desktop`×0 GPU 拒否、カスタム `/request` と余剰相乗り、`/config` 上限検証、`/start` カスタム指定・リセット、`/change`（`stopped`/`running`/`create_queued`/`start_queued`・ロールバック・予約競合・余剰解放キュー引き当て）、`/extend` 競合
6. `status.py` / `render.py`: カスタム vCPU/RAM 集計、0 GPU 予約ラベル `CPU`、カスタム表記と `CPUのみ` 表示、`render_change_vm_reply`
7. `provision/node_onboard`: 共有 IOMMU グループ検証が 0 GPU Flavor で誤爆しないこと
8. `proxmox/client.py`: 0 GPU での `create_vm` と GPU あり→0 GPU の `start_vm`（`hostpci` 削除）
9. `discord` / `cli`: `/change` と `vcpus`/`ram_gb` オプションの配線・autocomplete・JSON 契約

## 自己レビュー結果と対応（段階 4）

- `git diff origin/main -- src/ provision/ machines.yaml` を全行確認。
- **発見・修正 1（バグ予防）**: `dispatch_queue` 実行時の `plan_queue_dispatch` / `compute_blocked_gpu_pairs` が `node:<name>` スコープの `vm.max_vcpus` / `vm.max_ram_gb` 上限を考慮していなかったため、`scheduler.node_within_resource_limits` に集約し、`settings` を渡して一貫適用するよう修正。あわせて `test_queue_dispatch_respects_node_scoped_vcpu_limit` を追加。
- **発見・修正 2（重複整理）**: `status.py` と `vms.py` に重複していたリソース上限判定を `scheduler.node_within_resource_limits` に統合し、`discord/commands.py` の `ac_start_flavor` / `ac_change_flavor` の重複を `_flavor_choices_for_vm_namespace` にまとめた。
- **境界・規約確認**: `mlgate_core` の外部 I/O 非依存（`test_layers.py` 通過）、カプセル化、本番隔離、diff の要求トレース性をすべて確認済み。
