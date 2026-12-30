# `/restart` 時の QGA タイムアウトによるロールバック漏れと `already running` 修正

作成日: 2026-12-30 / ブランチ: `fix/2026-12-30/rollback-start-vm-on-qga-timeout` / フロー: `solo-dev-cycle`

## 段階 1: 計画

### 現象と原因

本番ログ（`pve-4060-dual` / VM 100）：
1. `QEMU Guest Agent ping timed out for VM 100 on pve-4060-dual: HTTP 500: {"message":"QEMU guest agent is not running\n","data":null}`
2. `Proxmox task UPID:pve-4060-dual:...:qmstart:100:ml-gate@pam!ml-gate: failed with exitstatus='VM 100 already running'`

原因は 2 つの連鎖バグ：
1. `restart_vm`・`start_vm`・`dispatch_queue`（`start` パス）・`_auto_restart_vm_after_node_reboot` で `started_on_hypervisor = True` が `await hypervisor.start_vm(...)` の**後**にあったため、`POST .../status/start` 成功後の `_wait_for_qga` タイムアウトで例外が送出されるとロールバックの `shutdown_vm` がスキップされ、Proxmox 上は `running`（GPU 占有）のまま DB だけ `stopped` になるスプリットブレインが発生していた。
2. `HttpxProxmoxHypervisor.start_vm` は起動前に VM の実状態を確認せずに `PUT .../config` → `POST .../status/start` を実行していたため、Proxmox 上に `running` 残留した VM に対して `/start` すると `VM <id> already running` で永続的に詰む（DB 上 `stopped` のため `/shutdown` や `/restart` も拒否される）。

### 修正方針

- 公開インターフェース（シグネチャ）変更なし。
- **修正 1（ユースケース 4 箇所）**: `restart_vm`・`start_vm`・`dispatch_queue`・`_auto_restart_vm_after_node_reboot` で、`start_attempted = True` を `await hypervisor.start_vm(...)` の**直前**に立て、`start_vm` 内部で失敗した場合も必ず冪等な `hypervisor.shutdown_vm` でロールバックする。
- **修正 2（Proxmox アダプタ `start_vm`）**: `HttpxProxmoxHypervisor.start_vm` の先頭で `_get_vm_status_with_client` を確認し、既に `"running"` なら `_graceful_stop_vm` で停止してから `PUT .../config` → `POST .../status/start` を実行する（既に不整合状態になっている本番 VM 100 も `/start` で自己修復可能にする）。

### テスト観点

1. `restart_vm`・`start_vm`・`dispatch_queue`・`_auto_restart_vm_after_node_reboot` で `hypervisor.start_vm` が起動後に QGA タイムアウト相当で失敗したとき、ロールバック `shutdown_vm` が必ず呼ばれ Proxmox 上も `stopped` に戻ること。
2. `HttpxProxmoxHypervisor.start_vm` が既に `"running"` な残留 VM に対して呼ばれたとき、`status/shutdown`（必要時 `status/stop`）で停止してから `PUT .../config` → `POST .../status/start` → `agent/ping` の順で実行して復旧すること。

## 段階 2: テスト実装

- `tests/mlgate_core/test_vms.py`: `test_restart_and_start_qga_timeout_in_start_vm_rolls_back_via_shutdown`（`/restart`・`/start`・`dispatch_queue` の 3 経路で `start_vm` 内の QGA タイムアウト時に `shutdown_vm` が呼ばれ `stopped` へ戻ることを検証）
- `tests/mlgate_core/test_periodic.py`: `test_auto_restart_start_vm_qga_timeout_rolls_back_vm_to_stopped`（ノード再起動自動復旧で `start_vm` 内の QGA タイムアウト時に `shutdown_vm` で戻ることを検証）
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`: `test_start_vm_stops_stale_running_vm_before_reconfiguring_and_starting`（既に `running` な残留 VM を先に停止してから config 更新・起動することを検証）
- 全 3 テストが実装前に期待どおり red で失敗することを確認。

## 段階 3: 機能実装

- `src/mlgate_core/usecases/vms.py`（`dispatch_queue`・`restart_vm`・`start_vm`）および `src/mlgate_core/usecases/periodic.py`（`_auto_restart_vm_after_node_reboot`）で、`hypervisor.start_vm` 呼び出し直前にロールバック対象フラグを立て、`start_vm` 内の QGA タイムアウト等でも確実に `shutdown_vm` が走るように修正。
- `src/mlgate_adapters/proxmox/client.py` の `HttpxProxmoxHypervisor.start_vm` 先頭で `status/current == "running"` を検知したら `_graceful_stop_vm` で停止してから設定適用・起動するよう修正。
- `just run`（pre-commit・657 passed・pyright 0 errors）通過。

## 段階 4: 自己レビュー・リファクタリング

- `git diff src/` を確認し、`restart_vm` では `try:` の 1 行目が `hypervisor.start_vm` であり `start_attempted` フラグが常に `True` で冗長だったためフラグを削除して簡素化。

## 段階 5: ドキュメント

- `CHANGELOG.md` の `## [Unreleased]` → `### Fixed` に追記（その他仕様書・README への影響なし）。
