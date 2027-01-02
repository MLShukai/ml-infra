# Prometheus TSDB `/run` 枯渇障害の修復と再発防止

## 原因サマリ

- 本番 `192.168.200.2`（`ml-gate`）は USB SSD（`/dev/sda2` 113 GiB・空き 103 GiB）起動だが、Prometheus TSDB が `/run/prometheus-tsdb`（759 MiB tmpfs）に設定されていた。
- 2026-12-29 14:00 頃に空き容量不足で TSDB compaction の `preallocate` が失敗し始め、WAL が truncate されず 574 MiB まで膨張。2026-12-31 06:52 に `/run` が 100% 満杯になり、Prometheus の全 scrape commit と `journald` が停止した。
- 即時修復として `192.168.200.2` の `/run/prometheus-tsdb` を削除し、デフォルトパス（`/var/lib/prometheus/metrics2`）で `just gate-monitoring` を再実行。全 4 ノード・全稼働 VM・`journald` の復旧を確認済み。

## 段階 1: 計画

### 公開インターフェース・変更対象

1. `install.sh`
   - `render_prometheus_default()` と `stage_render` ターゲット `prometheus-default` を追加（`usage()` にも反映）。
   - `PROMETHEUS_TSDB_PATH`（任意）および `PROMETHEUS_TSDB_RETENTION_SIZE`（既定 `1GB`）を環境変数・`/etc/ml-gate/env` から解決（呼び出し元環境変数優先）し、`ARGS="--storage.tsdb.retention.time=2d --storage.tsdb.retention.size=<size> --web.enable-lifecycle"`（パス指定時は先頭に `--storage.tsdb.path=<path>`）を出力。
   - `stage_monitoring()` で `render_prometheus_default` を利用し、`PROMETHEUS_TSDB_PATH` が `/run/*` 配下の場合は `warn` で `/run` 共有 tmpfs 枯渇リスクを警告する。
2. `alerts/mlgate.rules.yml`
   - `MlGateStorageHigh` ルールを追加（`job="ml-gate", mountpoint="/"` の使用率 > 85% が 5 分継続で `warning`）。
   - 注: `prometheus-node-exporter` の既定除外設定により `/run` は `node_filesystem_*` に出力されないことを実機確認済みのため、TSDB の標準配置先である `/` を監視対象とする。
3. `tests/test_install_sh.py`
   - `render prometheus-default` の既定値・`PROMETHEUS_TSDB_PATH` 指定・`PROMETHEUS_TSDB_RETENTION_SIZE` 上書きおよび呼び出し元優先を検証するテストを追加。
4. ドキュメント同期
   - `docs/operator-setup.md`、`specs/04_status_spec.md`、`CHANGELOG.md`。

### 設計境界・リスク確認

- `src/mlgate_core/` は無変更（`architecture-boundaries` 違反なし）。
- 秘密情報・本番 IP の混入なし。

## 段階 2〜5 の実施記録・自己レビュー

- 段階 2（テスト実装）: `tests/test_install_sh.py` に `test_render_prometheus_default_sets_retention_size_and_optional_path` を先行追加し、未実装で期待どおり失敗（red）を確認。
- 段階 3（機能実装）: `install.sh` に `render_prometheus_default`・`stage_render prometheus-default`・`/run/*` 警告を追加、`alerts/mlgate.rules.yml` に `MlGateStorageHigh` を追加。`tests/test_install_sh.py`（6/6）と `promtool check rules`（6 rules）通過を確認。
- 段階 4（リファクタリング・自己レビュー）: diff 全行が要求にトレース可能で重複・不要変更なし。整理点なし。
- 段階 5（ドキュメント）: `docs/operator-setup.md`・`specs/04_status_spec.md`・`CHANGELOG.md` を同期。
