# 2026-12-20: NAS 側 `ml-smb` コンテナの自動更新機能（`ml-smb-updater`）

## 目的

`MLShukai/ml-infra` の `main` ブランチへ変更が push（マージ）された際、UGREEN NAS（UGOS Pro）上で稼働する `ml-smb` コンテナ（`192.168.200.3`）を手動操作なしで安全に自動更新できるようにする。

## 設計判断とトレードオフ

- **採用方式**：`provision/smb_container/compose.smb.yaml` に同梱する軽量サイドカーコンテナ `ml-smb-updater`（`Dockerfile.updater` + 標準ライブラリのみの `updater.py`）。
  - **採用理由**：
    1. UGOS Pro のホスト側 cron / systemd や SSH 有効化に一切依存せず、`restart: unless-stopped` で NAS 再起動・UGOS アップデート後も自動復帰する。
    2. Public リポジトリのため GitHub PAT 等の秘密情報が不要。
    3. `ml-gate` の `GitSelfUpdater` と同じく、GitHub `check-runs` API で CI 全通過コミットのみを適用し、さらに `provision/smb_container/` の対象ファイル（`Dockerfile` / `entrypoint.sh` / `smb.conf` / `compose.smb.yaml`）に差分があるときだけ再ビルドすることで、無関係なコミットによる VM の SMB マウント切断を防ぐ。
    4. 稼働中の `ml-smb` コンテナを `docker inspect` して Compose プロジェクト名・bind マウント・`ML_SMB_AUTHORIZED_KEYS`・IP を自動継承し、更新失敗／`healthy` タイムアウト時は旧イメージ ID を再タグ付けして `--no-build` で即座に自動ロールバックする。
    5. `ml-smb-updater` 自身は `macvlan`（`ml_lan`）へ接続せず既定 bridge ネットワークのみ使うため、LAN IP を消費しない。
  - **却下した代替案**：
    - `ml-gate` から NAS ホスト（`.200.11`）へ SSH する方式：UGOS は SSH を自動 OFF にする仕様であり、NAS ホストの特権 SSH 鍵を `ml-gate` へ置くのは境界防御に反するため却下。
    - GHCR + Watchtower 方式：`compose.smb.yaml` 自体の変更（`healthcheck` 等）を反映できず、失敗時ロールバックや変更パス絞り込みができないため却下。
- **PR #16 との独立性**：`Dockerfile`・`entrypoint.sh` には触れず、`compose.smb.yaml` への追加はファイル末尾・`tests/provision/test_iso_and_smb.py` への追加もファイル末尾に限定してコンフリクトを回避する。

## 段階 1: 計画

### 公開インターフェース

- `provision/smb_container/updater.py`（`provision.smb_container.updater`）
  - `WATCHED_PATHS`: `Dockerfile` / `entrypoint.sh` / `smb.conf` / `compose.smb.yaml`
  - `CommandResult`, `UpdaterConfig`（`from_env` 付き）, `UpdaterState`, `UpdateOutcome`
  - `CommandRunner`, `CiChecker`（`GitHubCiChecker`）, `SmbContainerUpdater`（`run_once(force=False)`, `run_forever(max_iterations=None)`）, `main(argv=None)`
- `provision/smb_container/Dockerfile.updater`
- `provision/smb_container/compose.smb.yaml`（`ml-smb-updater` サービス追加）
- `provision/smb_container/__init__.py`（`provision.smb_container.updater` をテストから型安全に import できるようにする）

### テスト観点

- `tests/provision/test_smb_updater.py`:
  - `UpdaterConfig.from_env` の既定値・環境変数上書き・不正値エラー
  - 初回起動時の `initialized`（リビルドしない）と `force=True` の即時更新
  - `disabled` / `up_to_date` / `skipped_failed` / `synced_no_rebuild` / `waiting_ci`
  - 正常更新（`docker inspect` からのプロジェクト名・bind マウント・`ML_SMB_AUTHORIZED_KEYS`・`SMB_IP` 継承、`up -d --build --no-deps ml-smb`、health 待機、`updater-state.json` 原子的保存）
  - ビルド失敗・`unhealthy` タイムアウト時の自動ロールバック（旧イメージ再タグ付け＋`--no-build` 起動、`last_failed_sha` 記録）
  - `GitHubCiChecker` の判定（全成功・実行中・失敗・空配列・HTTP エラー）
- `tests/provision/test_iso_and_smb.py`:
  - `Dockerfile.updater` と `compose.smb.yaml` の `ml-smb-updater` 構成契約

### 設計境界・リスク

- `src/mlgate_core/` には変更なし。
- 秘密情報は一切含めず、本番セグメント（`192.168.200.0/22`）や本番 NAS には接続しない。
- リスク：`docker:27-cli` 上の `python3` バージョン互換性と `tini` パスを段階 4 のローカル隔離 Docker ビルドで実地確認する。

## 段階 2〜5 の実施結果・自己レビュー

- **段階 2（テスト実装）**: `tests/provision/test_smb_updater.py` と `tests/provision/test_iso_and_smb.py`（`TestSmbUpdaterArtifacts`）を先行作成し、red を確認。
- **段階 3（機能実装）**: `provision/smb_container/{__init__.py,updater.py,Dockerfile.updater,compose.smb.yaml}` を実装し、`just run`（pre-commit / pytest 448 passed / pyright 0 errors）を通過。
- **段階 4（自己レビュー・隔離ローカル Docker 検証）**:
  - `Dockerfile.updater`（`docker:27-cli`）ビルドで Python 3.12.16 / Docker 27.5.1 / Docker Compose v2.33.0 / git 2.47.2 / `/sbin/tini` を確認。
  - 実 `git` 検証で、ホスト bind マウント時の `dubious ownership` 回避のため `git config --system --add safe.directory '*'` を追加。
  - 300 秒ポーリング待機中の `SIGTERM` による即時クリーン終了のため `time.sleep` から `threading.Event.wait` に改善し、`updater-state.json` を `0644` にしてホスト側からの状態確認も容易化。
  - 実 `git` での `initialized` → `synced_no_rebuild`、`docker stop` クリーン終了を確認。
- **段階 5（ドキュメント）**: `CHANGELOG.md` と `docs/operator-setup.md` を最小差分で同期。
