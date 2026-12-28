# Fix: `wait_for_node_recovery` の Proxmox HTTPS API 応答待ちと `host.fw` 管理用 ICMP 許可

## 1. 計画

### 背景・根拠

- 実機（`pve-3070`）で `just ctl node onboard pve-3070` を実行した際、Step 3 (`vfio`) の再起動後に以下の通り失敗した：
  - `11:59:37`: `Node recovered after reboot.`
  - `11:59:37`（同秒）: `Step 4/7: inventory` → `Proxmox API GET /nodes/pve-3070/status failed: All connection attempts failed`
- `wait_for_node_recovery`（`provision/node_onboard/onboard.py`）は SSH 経由のローカル CLI `pvesh get /nodes/<name>/status` の成功のみで復帰と判定していたが、`pvesh` は外部 HTTPS API デーモン `pveproxy`（`:8006`）の Listen 完了前でも終了コード 0 を返すため、直後の `HttpxProxmoxHypervisor.probe_node_inventory` が Connection Refused で即失敗していた。
- あわせて、`_render_host_fw` が生成する `/etc/pve/nodes/<node>/host.fw` は `ml_gate_ip` / `corp_subnet_cidr` からの TCP 22 / 8006 / 9100 のみを許可しており ICMP が未許可のため、`pve-firewall` 有効化後は `ml-gate` からの `ping` が常に 100% packet loss でハングし、疎通診断を妨げていた。

### 公開インターフェース

1. `provision/node_onboard/onboard.py`:
   ```python
   async def wait_for_node_recovery(
       runner: SshRunner,
       node: Node,
       *,
       previous_boot_id: str | None = None,
       api_ready_check: Callable[[], Awaitable[object]] | None = None,
       sleep_fn: SleepFn = asyncio.sleep,
       poll_interval_s: float = 5.0,
       timeout_s: float = 300.0,
   ) -> None:
   ```
   - `boot_id` 変化、`systemctl is-system-running != stopping`、`pvesh get /nodes/<name>/status` 成功後、`api_ready_check` が指定されていれば `await api_ready_check()` が例外なく完了するまでリトライする。
   - `ExternalServiceError` は一時的未準備として捕捉・再試行し、タイムアウト時は直近のエラー内容をメッセージに含める。
2. `ProxmoxNodeProvisioner._wait_for_node_recovery`:
   - `api_ready_check=lambda: self._hypervisor.probe_node_inventory(node)` を渡し、Step 4 (`inventory`) と同一経路の Proxmox HTTPS API（`:8006`）が応答するまで待機する。
3. `ProxmoxNodeProvisioner._configure_firewall_and_monitoring`（`_render_host_fw`）:
   - `config.ml_gate_ip` および（非空のとき）`config.corp_subnet_cidr` からの `IN ACCEPT -source <src> -p icmp -log nolog` を追加する。テナント VM からの通信は従来通りデフォルト DROP を維持。

### テスト観点

- `wait_for_node_recovery`:
  - `pvesh` が 0 を返しても `api_ready_check` が `ExternalServiceError` を返す間は復帰せずリトライし、成功後に戻ること。
  - `api_ready_check` がタイムアウトまで失敗し続けた場合、直近のエラー理由を含む `ExternalServiceError` を送出すること。
- `ProxmoxNodeProvisioner.onboard_node`（公開インターフェース経由）:
  - VFIO 再起動直後に `hypervisor.probe_node_inventory` が一時的に `ExternalServiceError("All connection attempts failed")` を返してもリトライで復帰し、Step 4〜7 まで正常完了すること。
  - Step 5 で書き込まれる `/etc/pve/nodes/<node>/host.fw` に `ml_gate_ip`・`corp_subnet_cidr` の ICMP 許可ルールが含まれ、テナント VM サブネットは許可されないこと。

### 設計境界・リスク確認

- `src/mlgate_core/` には手を入れない（`Hypervisor` Protocol の変更も不要）。
- 秘密情報・本番隔離への影響なし。
- 既存呼び出し元は `api_ready_check=None` のデフォルトで後方互換を保つ。

## 2. テスト・実装・自己レビュー結果

- 段階 2（テスト実装）: `tests/provision/test_node_onboard.py` に `test_wait_for_node_recovery_waits_for_external_api_and_reports_last_error` と `test_onboard_waits_for_hypervisor_api_after_reboot_and_allows_mgmt_icmp` を追加し、実装前に期待通り red を確認。
- 段階 3（機能実装）: `provision/node_onboard/onboard.py` を修正し、`just run` が green（590 passed, 10 skipped, pyright 0 errors）になることを確認。
- 段階 4（自己レビュー）:
  - `git diff` を確認し、遅い HTTP タイムアウト時に `slept` だけだと実時間ベースで `timeout_s` を大きく超過し得る点に気付き、`elapsed = max(loop.time() - start, slept)` による実時間ガードを追加（`HttpxProxmoxHypervisor._wait_for_task` と同じ慣例）。
  - 層分離・秘密情報・本番隔離・テストの決定性・diff スコープすべて問題なし。
- 段階 5（ドキュメント）: `CHANGELOG.md` の `## [Unreleased] -> ### Fixed` に追記。
