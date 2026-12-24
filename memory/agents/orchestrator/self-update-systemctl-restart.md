# `GitSelfUpdater` 自己再起動時の誤ロールバック修正

## 1. 計画

### 原因
- `GitSelfUpdater.check_and_update()` が `systemctl restart ml-gate.service` を同期実行していたため、systemd（`KillMode=control-group`）が cgroup 内の子プロセス `systemctl` 自身にも `SIGTERM` を送信し、`returncode = -15` で終了していた。
- `daemon.py` の `SIGTERM` ハンドラは実行中の `5m` tick 完了を待つため、`RuntimeError` を捕捉した `except` ブロックが停止直前に `git checkout <old_sha>`・DB ロールバック・`last_failed_commit` 記録を完遂し、再起動後の新プロセスが旧コミットで起動する現象が起きていた。
- また `updater.py` の `uv sync --frozen` には `install.sh` と異なり `--no-dev` が抜けていた。

### 修正方針
- `src/mlgate_adapters/git/updater.py`:
  - `systemctl restart --no-block <service>` を使用し、systemd へのジョブ投入後すぐ終了させる。
  - 仮に `--no-block` でも `SIGTERM` が子プロセスへ先行到達して `-signal.SIGTERM` または `128 + signal.SIGTERM` で終了した場合は、自己再起動が発火した正常系として扱いロールバックしない。
  - `uv sync --frozen --no-dev` に統一する（更新・ロールバック両方）。

### テスト観点
1. 正常更新で `["uv", "sync", "--frozen", "--no-dev"]` と `["systemctl", "restart", "--no-block", "ml-gate.service"]` が実行されること。
2. `systemctl restart --no-block` が `-signal.SIGTERM` / `143` で終了してもロールバックせず `updated=True`・`last_failed_commit` 未記録となること。
3. `systemctl restart --no-block` が `returncode=1` 等の通常エラー時はロールバックし、`last_failed_commit` が記録されること。

## 4. 自己レビュー結果
- 読み直したが整理点なし。`mlgate_core` の変更なし、公開インターフェース不変、最小限の diff で要求に直結している。
