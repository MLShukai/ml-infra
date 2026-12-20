# 2026-12-20: VM ごと・ユーザーごとのディスク使用量確認（`/status mine` 拡張・管理者向け `/status users`）

## 目的

- 利用者が自分の保有 VM 数と各 VM のディスク実使用量（シンプロビジョニング実消費量・割当上限・合計）を `/status mine` / ［自分の VM］ボタンで確認できるようにする。
- 管理者が `/status users`（および `mlgatectl status users`）で全ユーザーの VM 数・VM 別内訳・ディスク実使用量合計・クラスタ全体合計・ノードプール使用量を一覧できるようにする。
- ノードオンボード時に `local-zfs` へ `pvesm set local-zfs --sparse 1` を明示設定し、シンプロビジョニングを確実に保証する。

## 段階 1: 計画

### 公開インターフェース

1. **コア型（`src/mlgate_core/types.py`）**
   - `VmDiskPoolUsage(pool: str, used_bytes: int | None, allocated_bytes: int)`
   - `VmDiskUsage(node: str, vmid: int, used_bytes: int | None, allocated_bytes: int, pools: tuple[VmDiskPoolUsage, ...] = (), used_partial: bool = False)`
   - `VmStatusEntry.disk: VmDiskUsage | None = None`
   - `UserStatusSummary(username: str, vm_limit: int, vms: tuple[VmStatusEntry, ...] = (), running_count: int = 0, stopped_count: int = 0, queued_count: int = 0, total_disk_used_bytes: int = 0, total_disk_allocated_bytes: int = 0, disk_known_count: int = 0)`
   - `StatusListResult`: `mode: Literal["cluster", "mine", "users"]`, `user_summaries`, `cluster_storage_pools`, `total_disk_used_bytes`, `total_disk_allocated_bytes`, `total_vm_count`, `total_running_count`, `total_stopped_count`, `total_queued_count`
2. **ポート（`src/mlgate_core/ports.py`）**
   - `Hypervisor.get_node_vm_disks(self, node: Node) -> dict[int, VmDiskUsage]`
3. **ユースケース（`src/mlgate_core/usecases/status.py`）**
   - `get_status_list(..., hypervisor: Hypervisor | None = None)`
     - `selector="mine"`: 所有 VM のあるノードのみ `get_node_vm_disks` を並列取得（一部ノード障害時は部分失敗として継続）し、各 VM と合計のディスク使用量を返す。
     - `selector="users"`: `require_admin_actor` で管理者限定。全ユーザー＋クラスタ全体合計＋プール使用量を算出し、10 ユーザー/ページでページング。
4. **純粋レンダラ（`src/mlgate_core/render.py`）**
   - `USERS_PAGE_SIZE = 10`
   - `render_status_list`: `mode="mine"` に VM ごとのディスク実使用量・合計を表示、`mode="users"` で全体集計＋プール状況＋ユーザー別一覧・VM 内訳と `更新`/`前へ`/`次へ` ボタンを描画（Embed 4,096 文字制限内に収める）。
5. **アダプタ・オンボード**
   - `HttpxProxmoxHypervisor.get_node_vm_disks`: `GET /nodes/{node}/storage` で存在する追跡プール（`local-zfs`, `fast`, `hdd`）を確認し、`GET /nodes/{node}/storage/{pool}/content?content=images` を取得して `vmid` 単位に集計。
   - Discord `/status`・autocomplete・`StatusRefreshView`・`_reply_board_mine` および CLI `mlgatectl status` に `users` モードと `hypervisor` 引数を配線。
   - `provision/node_onboard/storage.py` (`ensure_extra_pools`): `local-zfs` が存在すれば `pvesm set local-zfs --sparse 1` を実行。

### 設計境界

- `src/mlgate_core/` は標準ライブラリ（`asyncio` を含む）のみで完結し、`httpx`・`discord`・`sqlite3` に依存しない。

## 段階 2〜5 の実施結果・自己レビュー

- **段階 2（テスト実装）**: `test_status.py` / `test_render.py` / `test_proxmox_client.py` / `test_node_onboard.py` / `test_discord.py` / `test_cli.py` に仕様テストを先行追加。
- **段階 3（機能実装）**: `VmDiskPoolUsage` / `VmDiskUsage` / `UserStatusSummary`・`Hypervisor.get_node_vm_disks`・`get_status_list`（`mine` / `users`）・`render_status_list`・`HttpxProxmoxHypervisor.get_node_vm_disks`・Discord/CLI 配線・`pvesm set local-zfs --sparse 1` を実装。
- **段階 4（自己レビュー）**:
  - `HttpxProxmoxHypervisor.get_node_vm_disks` の型絞り込み（`raw_used`）を `pyright` strict 準拠に整理。
  - `render_status_list` の `mode="users"` で全 VM が `used_bytes=None` の場合に「実使用 0.0GB」と誤表記しないよう「割当 X」表示へフォールバックするよう改善。
- **段階 5（ドキュメント）**: `specs/04_status_spec.md`・`docs/user-guide.md`・`docs/discord-readme.md`・`CHANGELOG.md` を同期し、`just run` 全通過を確認。
