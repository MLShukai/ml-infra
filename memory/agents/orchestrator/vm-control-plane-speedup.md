# PR 1: VM 起動・作成の制御プレーン高速化 (`vm-control-plane-speedup`)

## 段階 1: 計画

### 目的
`/request`・`/start`・`/restart`・キュー引き当てにおける制御プレーン側の待機・RTT・直列実行オーバーヘッドを安全に削減する（テンプレート再構築不要・本番デプロイ即効）。

### 公開インターフェース
- `HttpxProxmoxHypervisor` (`src/mlgate_adapters/proxmox/client.py`):
  - 既存の `__init__` および `Hypervisor` プロトコルメソッドのシグネチャは不変。
  - `async def aclose(self) -> None` を追加し、再利用中のノード別 `httpx.AsyncClient` をすべて閉じる（`RuntimeContainer.aclose()` が `_AsyncClosable` 経由で自動呼び出し）。
- `AsyncSshSmbGateway` (`src/mlgate_adapters/smb/client.py`):
  - 公開シグネチャ不変。
- `mlgate_core.usecases.vms` (`src/mlgate_core/usecases/vms.py`):
  - 公開シグネチャ・戻り値・例外契約は不変。

### 実装ステップ
1. `HttpxProxmoxHypervisor`:
   - 適応型ポーリング: `min(0.2, cap)` から開始し、リトライごとに `min(delay * 2, cap)` へ増加（`_wait_for_task`, `_wait_for_qga`, `_qga_exec`, `_graceful_stop_vm`）。
   - PCI マッピングキャッシュ: `_pci_mapping_cache: dict[tuple[str, str], str]` を保持し、全 `assigned_gpus` がヒットしていれば `GET /hardware/pci`・`GET /cluster/mapping/pci` をスキップ。キャッシュ利用時の `PUT /qemu/{vmid}/config` が `ExternalServiceError` となった場合のみキャッシュを破棄して `_ensure_pci_mappings(..., force_refresh=True)` で再同期し 1 回リトライする。
   - ノード別 `httpx.AsyncClient` の再利用: `client_factory is None` のとき `(node.name, base_url, token_id, secret)` に紐づくクライアントを保持して Keep-Alive を活かし、トークンや URL が変わった場合は旧クライアントを `aclose()` して張り直す。`aclose()` で全クライアントを閉じる。
2. `AsyncSshSmbGateway`:
   - `ensure_user` の POSIX/Samba 設定 5 コマンドを `&&` で 1 コマンドに統合（`smbpasswd -s -a` 以外のコマンドには `</dev/null` を付与し、stdin のパスワードが確実に `smbpasswd -s -a` へ届くようにする）。`users.json` 同期と合わせて 6 SSH 呼び出し → 2 SSH 呼び出しに削減。
   - `disable_user` / `enable_user` / `delete_user` の複数コマンドも 1 コマンドに統合。
3. `mlgate_core.usecases.vms`:
   - `request_vm` / `start_vm` / `dispatch_queue`: `ensure_smb_secret` と `hypervisor.create_vm` / `hypervisor.start_vm` を `asyncio.gather` で並列実行（例外時は既存ロールバックを維持）。
   - `request_vm` / `start_vm` / `shutdown_vm` / `dispatch_queue`: `rebuild_tailscale_acl` と `sync_prometheus_targets` を `asyncio.gather` で並列実行。

### テスト観点
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`:
  - 適応型ポーリングが `0.2 -> 0.4 -> 0.8 -> 1.0` の遅延列で呼ばれること（タスク・QGA ping・QGA exec）。
  - 連続した `create_vm` / `start_vm` で 2 回目は PCI ハードウェア・マッピング API を再取得しないこと。
  - キャッシュ使用時に `PUT /config` が失敗した場合、キャッシュを破棄して再同期・1 回リトライして成功すること。
  - 同一ノードで `httpx.AsyncClient` が再利用され、`aclose()` で閉じられ、トークン更新時に新しい認証情報へ切り替わること。
- `tests/mlgate_adapters/smb/test_smb_gateway.py`:
  - `ensure_user` が 2 回の SSH 呼び出しで完了し、パスワードが stdin のみで渡されること。
  - `disable_user` / `enable_user` / `delete_user` が統合されたコマンド数で動作すること。
- `tests/mlgate_core/test_vms.py`:
  - `request_vm` / `start_vm` で `ensure_smb_secret` と `create_vm` / `start_vm` が並行実行され、片方失敗時にロールバック（`destroy_vm` / `shutdown_vm`）されること。
  - `rebuild_tailscale_acl` と `sync_prometheus_targets` が並行実行されること。

### リスクと緩和策
- PCI マッピングの Proxmox 側手動削除: キャッシュ利用時の `PUT /config` 失敗時に 1 回だけキャッシュ破棄＋再同期リトライすることで自己修復する。
- `asyncio.gather` の片側失敗: `return_exceptions=False` だと未完了タスクがキャンセルされる前にバックグラウンドで残る可能性があるため、ロールバック前に両タスクの完了/収束を保証するヘルパー（`return_exceptions=True` で両方待ってから例外再送出）を使い、クリーンにロールバックする。
- `httpx.AsyncClient` の再利用とトークン更新: トークン `(token_id, secret)` と `base_url` をキャッシュキーに含め、変更時は古いクライアントを `aclose()` して張り直す。

## 段階 2: テスト実装
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`、`tests/mlgate_adapters/smb/test_smb_gateway.py`、`tests/mlgate_core/test_vms.py` に新規テスト 5 件を追加し、実装前にすべて期待どおり失敗（red）することを確認。

## 段階 3: 機能実装
- `HttpxProxmoxHypervisor` の適応型ポーリング、ノード別 `httpx.AsyncClient` 再利用 + `aclose()`、PCI マッピングキャッシュ + `PUT /config` 失敗時セルフヒールを実装。
- `AsyncSshSmbGateway` のコマンドバッチ化を実装。
- `mlgate_core.usecases.vms` の `_gather_pair` による並列化を実装。
- `just run`（pre-commit / pytest 672 passed / pyright 0 errors）通過。

## 段階 4: リファクタリング・自己レビュー
- `git diff main...HEAD` を通し確認。公開 IF・設計境界（`tests/test_layers.py`）・カプセル化（`_` prefix）・秘密情報の stdin 伝達・ロールバック収束性すべて問題なし。追加の整理点なし。

## 段階 5: ドキュメント
- `CHANGELOG.md` の `## [Unreleased]` に変更点を追記。
