# graceful-destroy-vm 開発記録

## 段階 1: 計画

### 背景・目的
- `pve-5070ti`（RTX 5070 Ti / Blackwell）で起動中の VM に対し `/destroy` を実行した際、`HttpxProxmoxHypervisor.destroy_vm()` が graceful な `status/shutdown` を行わず直接 `status/stop`（強制電源断）していた。
- その結果、ゲスト側 `nvidia-open` ドライバが GSP ファームウェアの WPR2 を解放できず、次回の VM 起動で `unexpected WPR2 already up, cannot proceed with booting GSP`（`RmInitAdapter failed`）により `nvidia-smi` が失敗する問題が発生した。
- 同様に `desktop` モードの Ryzen 8700G iGPU でも `/destroy` 時に `mlgate-amdgpu-unbind.service` が実行されずに強制切断される問題があった。

### 公開インターフェース
- `Hypervisor.destroy_vm(self, node: Node, *, vmid: int) -> None`（`src/mlgate_core/ports.py`）：変更なし。
- `HttpxProxmoxHypervisor.__init__`（`src/mlgate_adapters/proxmox/client.py`）：キーワード引数 `destroy_shutdown_timeout_s: int = 60` を追加（既存呼び出しと後方互換）。

### 実装ステップ
1. `HttpxProxmoxHypervisor` に private ヘルパー `_graceful_stop_vm(client, node_name, vmid, *, timeout_s)` を抽出し、`shutdown_vm()` と `destroy_vm()` で共有する。
2. `destroy_vm()` で VM が `running` の場合、`_graceful_stop_vm(..., timeout_s=self._destroy_shutdown_timeout_s)` を実行してから `DELETE`（`purge=1`, `destroy-unreferenced-disks=1`）を行う。
3. 既存・新規の契約テストで graceful 成功、タイムアウト時の `status/stop` フォールバック、shutdown API エラー時の `status/stop` フォールバック、`stopped` VM の直接削除、`missing` VM の無操作を検証する。

### 設計境界・リスク確認
- `src/mlgate_core/` は無変更（`architecture-boundaries` 完全維持）。
- 起動中 VM の `/destroy` は正常系で数秒、ハング時でも最大 `destroy_shutdown_timeout_s`（60 秒）で `status/stop` へフォールバックして完了する。

## 段階 2〜5: 実装・自己レビュー・ドキュメント結果

- 段階 2（テスト実装）: `tests/mlgate_adapters/proxmox/test_proxmox_client.py` に graceful shutdown 成功・timeout/shutdown_error フォールバック・stopped VM 直接削除のテストを追加し、実装前に 3 件の期待通りの失敗（red）を確認。
- 段階 3（機能実装）: `src/mlgate_adapters/proxmox/client.py` に `destroy_shutdown_timeout_s: int = 60` と `_graceful_stop_vm()` を追加し、`shutdown_vm()` / `destroy_vm()` で共有。`just run`（492 passed, pyright 0 errors）通過。
- 段階 4（自己レビュー・リファクタリング）: `git diff main` を精査し、`test_destroy_vm_and_get_vm_status` 内の未使用変数 `vm_states` を除去。設計境界（`mlgate_core/` 無変更）・カプセル化（`_` prefix）・公開 IF テストすべて問題なし。
- 段階 5（ドキュメント）: `destroy_vm` docstring と `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` を更新。
