# 同一ユーザー VM 間通信の許可（solo-dev-cycle 記録）

## 段階 1: 計画

### 要件

同じユーザーが所有する稼働中（`running`）の VM 同士で、物理ノードを跨ぐ場合も含めて直接通信（全プロトコル・全ポート双方向）を可能にする。異なるユーザーの VM 間、インフラ帯（Proxmox 管理画面・`ml-gate`・UGREEN NAS 本体等）、社内網（`192.168.100.0/23`）の遮断は維持する。

### 設計判断と理由（推奨案で進行）

1. **許可対象**: 同一ユーザーの `running` 中の他 VM の固定 IP のみ（`Tailscale ACL` の「現在 `running` 中の VM のみ許可」ポリシーと一貫し、電源断ノード上の `stopped` VM に不要な API 呼び出しを行わない）。
2. **ルール表現**: `build_vm_firewall_rules` で個別ルール（`OUT ACCEPT dest=<peer_ip>` と `IN ACCEPT source=<peer_ip>`）を各 `DROP` ルールの直前に挿入する。`vm.max_per_user` 既定 5 台でピア最大 4 台のため IPSet を新設せず既存 API で簡潔・高可読に収める。
3. **無瞬断・冪等適用**: `HttpxProxmoxHypervisor._apply_firewall` は `GET .../firewall/rules` で既存ルールを比較し一致すれば `PUT options` のみで終了。変更時は `PUT options` → 新ルールを `pos=0` へ逆順 `POST` → 後ろに押し出された旧ルールを降順 `DELETE` の順で実行し、稼働中 VM でも一瞬たりともフェイルオープンにならない。
4. **ドリフト修復**: `bot_state`（`vm_fw_peers:<vm_id>`）に適用済みピア IP 一覧を記録し、1 分定期処理（`run_1m_tasks`）で不一致の `running` VM（アップグレード直後の既存 VM や一時的なノード障害で同期失敗した VM）を自動修復する。`saved is None` かつピア 0 台の場合は既存ルール（ピアなし）と一致するため無駄な API 呼び出しを行わない。
5. **障害隔離**: 対象 VM 自身の `create_vm` / `start_vm` におけるファイアウォール設定失敗はセキュリティ不変条件として例外送出・ロールバックする。一方、既存ピア VM への `sync_user_vm_firewalls` はノード単位でベストエフォート隔離し、失敗分は `bot_state` 未更新のまま 1 分定期処理で自動再同期する。
6. **スコープ外**: VM 内 `/etc/hosts` 自動更新や VM 間 SSH 秘密鍵配布は含めない（L3/L4 通信許可に限定）。

### 公開インターフェース

- `mlgate_core.scheduler.build_vm_firewall_rules(core_config: CoreConfig, *, peer_ips: Iterable[str] = (), self_ip: str | None = None) -> list[dict[str, object]]`
- `mlgate_core.ports.Hypervisor`:
  - `start_vm(..., firewall_rules: Sequence[dict[str, object]] | None = None) -> None`
  - `sync_firewall_rules(self, node: Node, *, vmid: int, firewall_rules: Sequence[dict[str, object]]) -> None`
- `mlgate_core.usecases._common`:
  - `sync_user_vm_firewalls(...) -> list[tuple[str, str]]`
  - `resolve_same_user_peer_ips(...) -> tuple[str, ...]`
  - `record_vm_firewall_peers(...)` / `clear_vm_firewall_state(...)`
- `mlgate_adapters.proxmox.client.HttpxProxmoxHypervisor`:
  - `start_vm(..., firewall_rules: Sequence[dict[str, object]] | None = None) -> None`
  - `sync_firewall_rules(self, node: Node, *, vmid: int, firewall_rules: Sequence[dict[str, object]]) -> None`
  - `_apply_firewall(...)` の冪等チェックと insert-first / delete-old 更新

### テスト観点

1. **スケジューラ (`tests/mlgate_core/test_scheduler.py`)**:
   - `peer_ips` 未指定時は従来と同じ 8 ルール。
   - `peer_ips` 指定時、各ピアの `OUT ACCEPT dest=<ip>` が `OUT DROP vm_subnet_cidr` より前に、`IN ACCEPT source=<ip>` が `IN DROP vm_subnet_cidr` より前に配置される。
   - 重複排除、`self_ip` 除外、IPv4 昇順の決定性、他サブネット DROP 維持。
2. **Proxmox アダプタ (`tests/mlgate_adapters/proxmox/test_proxmox_client.py`)**:
   - `sync_firewall_rules`: ルール変更時に `PUT options` → 先頭へ新ルール `POST` → 後ろに押し出された旧ルールを降順 `DELETE`（フェイルクローズ維持）。
   - `sync_firewall_rules` の冪等性: 既存ルールと一致する場合は `POST`/`DELETE` を発行しない。
   - `start_vm` に `firewall_rules` を渡すと `status/start` 前にファイアウォールが適用される。
3. **VM ライフサイクル (`tests/mlgate_core/test_vms.py`)**:
   - 同一ユーザーの 2 台目 `/request` で新規 VM と既存 `running` VM 双方のファイアウォールに相互ピア IP が入り、別ユーザーの VM の IP は入らない。
   - `/shutdown` と `/destroy`（`running` 時）で残存する同一ユーザーの `running` VM から停止・破棄 VM の IP が除去される。
   - `/start`（停止中 VM の再開）で最新ピア一覧を適用してから起動し、既存 `running` VM にも追加される。`/start` 失敗時は既存 `running` VM のルールが変わらない。
   - `dispatch_queue`（複数台同時引き当て含む）で同一ユーザーの全 `running` VM が相互許可に収束する。
   - `/restart` 失敗ロールバック時に残存ピア VM から失敗 VM の IP が除去される。
   - 既存ピア VM への同期失敗が新規 VM 起動をロールバックさせない（障害隔離）。
4. **定期処理 (`tests/mlgate_core/test_periodic.py`)**:
   - 期限切れ自動停止・ゲスト `sudo poweroff`・`missing` 時に同一ユーザーの残存 `running` VM のルールから対象 IP が除去される。
   - アップグレード直後（`bot_state` 未記録かつ同一ユーザー 2 台以上 `running`）および前回同期失敗からの自動修復（1 分定期処理で収束し、2 回目は no-op）。
   - ノード再起動後の自動再起動時に最新ピア入りファイアウォールが渡される。

## 段階 2: テスト実装

- `tests/mlgate_core/conftest.py` の `FakeHypervisor` に `vm_firewalls` 記録、`start_vm(..., firewall_rules=...)`、`sync_firewall_rules` を追加。
- `tests/mlgate_core/test_scheduler.py`、`tests/mlgate_adapters/proxmox/test_proxmox_client.py`、`tests/mlgate_core/test_vms.py`、`tests/mlgate_core/test_periodic.py` に計 8 件の仕様テストを追加し、すべて期待どおり Red になることを確認。

## 段階 3: 機能実装

- `src/mlgate_core/scheduler.py`: `normalize_peer_ips` および `build_vm_firewall_rules(..., peer_ips=..., self_ip=...)` を実装。
- `src/mlgate_core/ports.py`: `Hypervisor.start_vm` に `firewall_rules` 引数、`Hypervisor.sync_firewall_rules` を追加。
- `src/mlgate_core/usecases/_common.py`: `bot_state` による適用済みピア追跡（`vm_fw_peers:<vm_id>`）、`resolve_same_user_peer_ips`、`sync_user_vm_firewalls`（並列・ノード障害隔離・ドリフト限定モード対応）を実装。
- `src/mlgate_core/usecases/vms.py` / `periodic.py` / `users.py`: 全 VM 状態遷移と 1 分定期ドリフト修復に組み込み。
- `src/mlgate_adapters/proxmox/client.py`: `_apply_firewall` を冪等比較＋insert-first / delete-old 方式に刷新し、`sync_firewall_rules` と `start_vm` 起動前適用を実装。
- `just run` 通過（686 passed / pyright 0 errors）。

## 段階 4: 自己レビューとリファクタリング

- `git diff main -- src/` を通しで確認。
- 指摘・対応: `_normalize_firewall_rule` で `enable` キー省略時の正規化値を Proxmox VE の既定（無効）に合わせて `"0"` に修正（無効ルールを誤って有効と一致判定しないよう防御）。
- 設計境界・カプセル化・本番隔離・テストの公開 IF 準拠・diff の要求トレーサビリティに問題なし。

## 段階 5: ドキュメント同期

- `specs/01_resources.md` §2.3、`specs/02_user_management_spec.md` §6、`specs/07_test_environment.md` §3、`docs/user-guide.md`、`CHANGELOG.md` を現状実装と同期。
- 最後に `just run` で format（`mdformat` 含む）・全テスト・`pyright` の通過を確認。
