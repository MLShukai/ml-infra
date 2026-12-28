# periodic-1h-backup-resilience

## 段階 1: 計画

### 背景・原因
- `BackupStale` アラートが `local` / `remote` 両方同時に発火（2 時間超過）。
- `SchedulerLoop._run_ticker("1h", 3600.0)` が起動時に毎回丸々 `3600.0` 秒待機するため、1 時間未満の間隔で `GitSelfUpdater` による `ml-gate.service` 再起動が続くと `1h` タスク（restic バックアップ）が一度も実行されないまま 2 時間を超過する。
- 併せて、`run_1h_tasks` は前段処理（`process_due_deletions` / `retire_node` / `rebuild_tailscale_acl` / `sync_prometheus_targets`）と `backup.run_backup()` を直列実行しており、前段で例外が出るとバックアップ自体がスキップされてしまう。

### 公開インターフェース・変更設計
1. `src/mlgate_core/scheduler.py`:
   - `compute_initial_tick_delay(*, interval_s: float, last_run_at: datetime | None, now: datetime, min_delay_s: float = 0.0) -> float`
     - `last_run_at` が `None` または `elapsed >= interval_s` のときは `min(interval_s, max(0.0, min_delay_s))` を返す。
     - `elapsed < 0`（時計巻き戻り）は `interval_s` を返す。
     - それ以外は `max(floor_s, min(interval_s, interval_s - elapsed))` を返す。
2. `src/mlgate_core/usecases/_common.py`:
   - `LAST_1H_RUN_AT_KEY = "last_1h_run_at"` を追加。
3. `src/mlgate_core/types.py`:
   - `Periodic1hResult` に `errors: tuple[str, ...] = ()` を追加（後方互換）。
4. `src/mlgate_core/usecases/periodic.py`:
   - `run_1h_tasks` のシグネチャは変更しない。
   - 前段ステップ（`process_due_deletions` / ノードごとの `retire_node` / `rebuild_tailscale_acl` / `sync_prometheus_targets`）と `backup.run_backup()` の例外を個別に捕捉して `_LOGGER.exception(...)` に出力し、`errors` に記録して後続を実行する。
   - `backup.run_backup()` が例外を投げた場合は `BackupResult(local_ok=False, remote_ok=False, local_error=str(exc), remote_error=str(exc))` として `#alerts` に `backup_failed` を送信する。
   - 完了時に `registry.set_bot_state(LAST_1H_RUN_AT_KEY, clock.now().isoformat())` を保存する。
5. `src/mlgate_adapters/daemon.py`:
   - `SchedulerLoop` の公開シグネチャは変更しない。
   - `_initial_wait_interval(self, kind: TickKind, interval: float) -> float` を追加し、`kind == "1h"` の初回待機のみ `bot_state["last_1h_run_at"]` と `compute_initial_tick_delay(..., min_delay_s=self._interval_1m)` を使う。2 回目以降は通常の `interval`。

### テスト観点
- `tests/mlgate_core/test_scheduler.py`: `compute_initial_tick_delay` の各境界ケース（未記録・経過途中・期限ちょうど・期限超過・時刻巻き戻り・`min_delay_s > interval_s`）。
- `tests/mlgate_core/test_periodic.py`:
  - `run_1h_tasks` が `last_1h_run_at` を保存すること。
  - 前段ステップ（Tailscale ACL / Prometheus 同期 / due deletions 等）が例外を投げても `backup.run_backup()` が実行され、`res.errors` に記録され、`last_1h_run_at` も更新されること。
  - `backup.run_backup()` が例外を投げても `BackupResult(local_ok=False, remote_ok=False, ...)` と `#alerts` 通知と `res.errors` が返ること。
- `tests/mlgate_adapters/daemon/test_daemon.py`:
  - 再起動跨ぎで `1h` 初回待機時間が残り時間へ短縮され、2 回目以降は通常の `interval_1h` になること。
  - 連続再起動（例: 20 分ごとに `SchedulerLoop` を再生成）でも合計 1 時間経過時点で `1h` バックアップが枯渇せず実行されること。
  - `last_1h_run_at` 未設定／期限超過時は `interval_1m` 待機後に初回 `1h` が走ること。

### 設計境界・リスク
- `mlgate_core` の禁止 import は増やさない（標準ライブラリ `logging` / `datetime` のみ）。
- `min_delay_s = self._interval_1m`（本番 60 秒）により、起動直後の Discord Bot 未接続タイミングや短命テスト（`MlgateDaemon.start()`→`stop()`）で意図せず `1h` タスクが割り込むのを防ぐ。

## 段階 2〜3: テスト実装・機能実装の判断記録
- 計画時に `LAST_1H_RUN_AT_KEY` を `mlgate_core/usecases/_common.py` に置く予定だったが、`mlgate_adapters/daemon.py` から private な `_common` を import しないようにするため、`compute_initial_tick_delay` と同じ公開モジュール `src/mlgate_core/scheduler.py` へ配置した。
- テスト修正：`FakeMetricsClient(clock)` のコンストラクタ引数と `FakeTailscaleClient.sync_acl` / `FakeMetricsClient.sync_targets` のメソッド名・`@override` を実プロトコルに合わせて修正した。また `test_1h_ticker_preserves_remaining_delay_across_restarts` の 2 回目 sleep で停止前に `clock.advance` していた点を修正した。

## 段階 4: 自己レビュー・リファクタリング
- `git diff` 全行を確認：設計境界（`mlgate_core` の外部 I/O 非依存）・カプセル化（`_initial_wait_interval`）・秘密情報・無関係な変更なしを確認。
- テストの `final_sleep` の重複分岐を整理し、`60.0 in final_waits` / `3600.0 in final_waits` / `bk.runs == 2` を明示検証するように改善した。

## 段階 5: ドキュメント
- `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。`specs/`・`docs/` の仕様文面は 1 時間周期・2 時間しきい値のまま不変のため変更不要。
