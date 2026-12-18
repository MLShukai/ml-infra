# Discord プロファイル切替（`dev` ⇄ `prod`）

## 段階 1: 計画

### 背景・目的
`ml-gate`（Raspberry Pi 等）および物理 Proxmox VE ノード・`ml-smb`・SQLite（`registry.db`）は共通のまま、接続する Discord 環境（開発用 Discord サーバー / Bot / Alertmanager Webhook と、本番 Discord サーバー / Bot / Alertmanager Webhook）を 1 コマンドで即座に入れ替えられるようにする。

### 公開インターフェース・ファイル契約
1. **設定ファイル構成（`${MLGATE_ETC_DIR}`、既定 `/etc/ml-gate`）**:
   - `env`（`0600`）: 共通インフラ設定・秘密情報（`TS_OAUTH_*`, `RESTIC_PASSWORD`, `PVE_ADMIN_PASSWORD` 等）。従来の単一ファイル構成とも後方互換を保つ
   - `discord.dev.env`（`0600`）: 開発用 Discord 接続プロファイル（`DISCORD_TOKEN`, `MLGATE_DISCORD__*`, `MLGATE_DOCS__USER_GUIDE_URL`, `DISCORD_ALERT_WEBHOOK_URL`）。`./install.sh env` で未作成時のみ生成（上書きしない）
   - `discord.prod.env`（`0600`）: 本番用 Discord 接続プロファイル（同上）
   - `discord.env`: 現在有効なプロファイル（`discord.dev.env` または `discord.prod.env`）を指す相対シンボリックリンク
2. **環境変数ロード順序**:
   - `ml-gate.service`: `EnvironmentFile=/etc/ml-gate/env` の直後に `EnvironmentFile=-/etc/ml-gate/discord.env` を指定し、プロファイル側で Discord 関連変数を上書きする
   - `install.sh`（`read_env_priv` / `load_env_file` / `run_with_env_priv`）および `justfile`（`just ctl`）でも `env` → `discord.env`（存在時）の順に読み込む
3. **CLI / `just` レシピ**:
   - `./install.sh discord <dev|prod|status>`（省略時 `status`）
   - `./install.sh render discord-env`
   - `just gate-discord TARGET="status"`（`./install.sh discord "{{ TARGET }}"`）
4. **`./install.sh discord <dev|prod>` の振る舞い**:
   - 対象 `discord.<target>.env` の存在と、`env` + `discord.<target>.env` 合算後の `DISCORD_TOKEN` が空や `pending-discord-setup` でないことを事前検証する（不正なら切替せず非 0 終了）
   - `${MLGATE_ETC_DIR}/discord.env` シンボリックリンクを `discord.<target>.env` へ原子的に張り替える
   - `${MLGATE_VAR_DIR}/registry.db` が存在する場合は `status_messages` テーブルをクリアし、切替先 `#ml-status` に即座に常設ボードが再投稿されるようにする
   - `${PROMETHEUS_ETC_DIR}/alertmanager.yml` が既に存在する場合は新プロファイルの Webhook / `ROLE_ADMIN` で再生成し `prometheus-alertmanager` を再起動する
   - `${SYSTEMD_UNIT_DIR}/ml-gate.service` が存在する（有効化済み）場合はユニット定義を更新し `daemon-reload` + `restart ml-gate.service` + `is-active` 検証を行う（未有効化なら `just gate-enable` の案内を出す）

### テスト観点（`tests/test_install_sh.py`）
- `install.sh --help` に `discord` ステージが含まれること、`render discord-env` と `render unit`（`EnvironmentFile=-.../discord.env`）の出力検証
- `install.sh env` が `env`・`discord.dev.env`・`discord.prod.env` を `0600` で作成し、再実行で既存ファイルを上書きしないこと
- `install.sh discord dev` が未設定トークン（`pending-discord-setup`）を拒否し、シンボリックリンクを変更しないこと
- `install.sh discord dev` ⇄ `install.sh discord prod` で `discord.env` リンク・`alertmanager.yml` Webhook/Role・SQLite `status_messages` クリア・`ml-gate.service` / `prometheus-alertmanager` 再起動・`discord status` 表示が期待どおりに切り替わること
- `SUDO` 環境リセット下でも `run_with_env_priv`（`check` 等）がアクティブな `discord.env` の値を引き継ぐこと

### リスクと対策
- 切替先プロファイルのトークン未入力によるサービス停止を防ぐため、シンボリックリンク更新前に必ず合算環境変数の `DISCORD_TOKEN` を検証する
- 単一 `/etc/ml-gate/env` に直接 `DISCORD_TOKEN` を書く既存テスト・既存運用も `EnvironmentFile=-.../discord.env`（任意読込）によりそのまま動作を維持する

## 段階 2: テスト実装
- `tests/test_install_sh.py` に `discord` ステージ・`render discord-env`・`EnvironmentFile=-.../discord.env`・`discord.{dev,prod}.env`（`0600`）生成・`dev` ⇄ `prod` 切替（シンボリックリンク、Alertmanager Webhook/Role 再生成、SQLite `status_messages` クリア、`SUDO` 環境リセット越しの環境変数伝播）のテストを先行追加し、期待どおりの Red を確認した。

## 段階 3: 機能実装
- `install.sh` に `render_discord_env`、`stage_discord`、`read_single_env_priv` / `read_env_priv` の2段重ね読込、`run_with_env_priv` の2ファイル読込、`EnvironmentFile=-${MLGATE_ETC_DIR}/discord.env` を実装。
- `justfile` に `gate-discord TARGET="status"` レシピを追加し、`just ctl` でも `env` → `discord.env` の順に読み込むよう更新。`just run` Green を確認。

## 段階 4: リファクタリング・自己レビュー
- `git diff main` を通読し、以下の2点を簡素化:
  1. `stage_monitoring` と `stage_discord` に重複していた `alertmanager.yml` の所有者・権限決定と書き込みを `_write_alertmanager_config` に共通化。
  2. SQLite の `sqlite_master` 照会で `\x27` エスケープを廃止し、プレースホルダ `(?, ?)` に統一。
- `src/mlgate_core/` への変更 0 行（設計境界維持）、秘密情報の git 非混入、既存の単一 `/etc/ml-gate/env` 運用との互換性を確認。

## 段階 5: ドキュメント
- `docs/operator-setup.md`、`README.md`、`CHANGELOG.md` を `just gate-discord dev|prod|status` に対応させた。
