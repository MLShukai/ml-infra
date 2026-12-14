# 運用者セットアップガイド (`ml-infra`)

このガイドは、`ml-gates` コントロールプレーンと共用 ML マシン群を本番環境へ導入・運用するための手順をまとめたものです。設計の詳細仕様は [`specs/`](../specs/) を参照してください。

> **重要（本番隔離）**: 開発環境（`dev`）および結合試験（`test`, `192.168.250.0/24`）から本番セグメント（`192.168.200.0/24`）・本番 Discord・本番 Tailnet・本番 NAS に接続しないでください。

## 前提条件と開発コンテナ

日常の開発・検証は `compose.dev.yaml` の `dev` コンテナ内で行います（ホスト OS の Python 環境を汚しません）。

```bash
docker compose -f compose.dev.yaml up -d dev
docker compose -f compose.dev.yaml exec dev just run
```

本番サーバー（`ml-gates`）には Python 3.12+、`uv`、OpenSSH、`restic`、Prometheus / Alertmanager を用意します。秘密情報（トークン・OAuth 認証情報・パスワード・SSH 秘密鍵）は **git や `config/*.toml` に書かず**、環境変数ファイル（`/etc/ml-gates/env`、権限 `0600`）のみで渡します。

______________________________________________________________________

## ステップ 1: Discord Bot とサーバーの設定

1. **Discord アプリケーション & Bot 作成**

   - Discord Developer Portal で新規アプリケーションを作成し、Bot を追加します。
   - **Privileged Gateway Intents** で **Server Members Intent**（`intents.members = True`）を有効にします（`ml-admin` / `ml-user` ロール同期に必須）。
   - Bot トークンを発行し、後述の `/etc/ml-gates/env` の `DISCORD_TOKEN` に設定します。

2. **ロール作成**

   - `ml-user`: 一般利用者ロール
   - `ml-admin`: 管理者ロール

3. **チャンネル作成と閲覧・投稿権限**

   | チャンネル     | 閲覧可能なロール      | 書き込み可能な対象  | 用途                                                       |
   | -------------- | --------------------- | ------------------- | ---------------------------------------------------------- |
   | `#ml-status`   | `ml-user`, `ml-admin` | Bot のみ            | 全マシンの状態を示す常設メッセージ（20 台ごとに 1 投稿）   |
   | `#ml-activity` | `ml-user`, `ml-admin` | Bot のみ            | 占有・予約・明け渡し・メンテナンス・パッケージ追加の履歴   |
   | `#ml-commands` | `ml-user`, `ml-admin` | 全員                | コマンド実行場所・利用案内ピン留め・質問窓口               |
   | `#ml-admin`    | `ml-admin`            | Bot と管理者        | パッケージ承認待ち・管理者操作監査・削除予定・git 同期結果 |
   | `#ml-alerts`   | `ml-admin`            | Bot と Alertmanager | マシン応答なし・NAS・バックアップ・パッケージ同期の異常    |

4. **Bot に付与するサーバー権限**

   - `View Channels`（チャンネルを見る）
   - `Send Messages`（メッセージを送信）
   - `Embed Links`（埋め込みリンク）
   - `Read Message History`（メッセージ履歴を読む、`#ml-status` の常設メッセージ更新用）
   - `Use Application Commands`（アプリコマンドを使う）
   - （および DM 送信・メンバー一覧参照のため Server Members Intent）

5. **スラッシュコマンドの実行制限**

   - サーバー設定の「連携サービス（Integrations）」から、管理者向けコマンド（`/delete`、`/restore`、`/config`、`/package add`、`/package remove`、`/maintenance`）は `ml-admin` ロールのみ実行可能に制限します（Bot 側でも二重にロール検査を行います）。

6. **利用者向け案内のピン留め**

   - [`specs/12_user_guide.md`](../specs/12_user_guide.md) の内容を `#ml-commands` に投稿してピン留めします。
   - そのメッセージへの URL を `docs.user_guide_url`（または `MLGATES_DOCS__USER_GUIDE_URL`）に設定すると、初回 `/request` 時の DM に案内リンクが自動で添えられます。

7. **環境変数と `config/prod.toml` の設定**

   - Alertmanager 通知用に `#ml-alerts` の Discord Webhook を作成します（`DISCORD_ALERT_WEBHOOK_URL`）。
   - `/etc/ml-gates/env`（`chmod 600`）に秘密情報および環境上書きを記述します。

   ```bash
   ML_GATES_ENV=prod

   # Secrets (never commit to git or config/*.toml)
   DISCORD_TOKEN=<bot-token>
   TS_OAUTH_CLIENT_ID=<tailscale-oauth-client-id>
   TS_OAUTH_CLIENT_SECRET=<tailscale-oauth-client-secret>
   RESTIC_PASSWORD=<restic-repo-password>

   # Discord IDs (or set in deployed config/prod.toml [discord])
   MLGATES_DISCORD__GUILD_ID=<guild-id>
   MLGATES_DISCORD__ROLE_USER=<ml-user-role-id>
   MLGATES_DISCORD__ROLE_ADMIN=<ml-admin-role-id>
   MLGATES_DISCORD__CHANNEL_STATUS=<ml-status-channel-id>
   MLGATES_DISCORD__CHANNEL_ACTIVITY=<ml-activity-channel-id>
   MLGATES_DISCORD__CHANNEL_COMMANDS=<ml-commands-channel-id>
   MLGATES_DISCORD__CHANNEL_ADMIN=<ml-admin-channel-id>
   MLGATES_DISCORD__CHANNEL_ALERTS=<ml-alerts-channel-id>
   MLGATES_DOCS__USER_GUIDE_URL=<pinned-guide-message-url>
   ```

   `config/prod.toml` の `[discord]` または `MLGATES_DISCORD__*` 環境変数のいずれかで ID を指定できます。`[tailscale]`、`[paths]`、`[backup]`、`[git]` の各項目も本番環境に合わせて確認してください。

______________________________________________________________________

## ステップ 2: Tailscale OAuth・NAS・`restic` バックアップ

1. **Tailscale OAuth クライアント作成**

   - Tailscale Admin Console の **OAuth clients** からクライアントを発行し、デバイス招待・キー期限無効化・デバイス削除に必要なスコープ（`devices:core` / `device_invites` 相当）を付与します。
   - `TS_OAUTH_CLIENT_ID` と `TS_OAUTH_CLIENT_SECRET` を `/etc/ml-gates/env` に設定します。
   - `config/prod.toml` の `[tailscale] tailnet`（または `MLGATES_TAILSCALE__TAILNET`）に実際の tailnet 名を設定します。

2. **NAS NFS エクスポートと `/nas-admin`**

   - NAS 側で ML マシン用の `/nas`（`users/` と `datasets/`、個人ディレクトリは `root_squash` 有効）と、`ml-gates` 専用の管理用マウント `/nas-admin` を用意します。
   - `ml-gates` ホストで `/nas-admin` をマウントし、`config/prod.toml` の `paths.nas_admin_root = "/nas-admin"` と一致させます。
   - `mlgatectl machine onboard` 実行時に各 ML マシンへ `/nas` 自動マウント（`provision/deploys/nas.py`）を設定するには、`paths.nas_export`（または環境変数 `MLGATES_PATHS__NAS_EXPORT`、例: `"192.168.200.11:/volume1/ml-nas"`）を指定します。

3. **`restic` ローカル & SFTP リモートリポジトリ**

   - ローカル（NAS 上）とリモート（SFTP）の 2 系統の `restic` リポジトリを初期化します。

   ```bash
   export RESTIC_PASSWORD='<restic-repo-password>'
   restic -r /nas-admin/backup/ml-gates init
   restic -r sftp:backup-host:/srv/restic/ml-gates init
   ```

   - `config/prod.toml` の `[backup]` に `local_repo` と `remote_repo` を設定し、SFTP 鍵を使う場合は `[ssh] backup_sftp_key_path` を指定します。
   - バックアップ成功時刻は `paths.backup_textfile_path`（既定: `/var/lib/prometheus/node-exporter/mlgate_backup.prom`）に書き出され、`BackupStale` アラートで監視されます。

4. **Prometheus / Alertmanager**

   - `provision/templates/prometheus.yml.j2` と `provision/templates/alertmanager.yml.j2` を基に設定を配置します。
   - Alertmanager 側には `DISCORD_ALERT_WEBHOOK_URL` と `DISCORD_ROLE_ADMIN_ID`（`MachineDown` 発生時の `<@&...>` メンション用）を渡します。

______________________________________________________________________

## ステップ 3: `ml-gates` のデプロイ

1. **リポジトリ配置と依存インストール**

   ```bash
   sudo mkdir -p /opt/ml-gates /etc/ml-gates/ssh /var/lib/ml-gates/snapshot
   sudo git clone https://github.com/MLShukai/ml-infra.git /etc/ml-gates/ml-infra
   cd /opt/ml-gates
   uv venv .venv --python 3.12
   uv sync --project /etc/ml-gates/ml-infra
   ```

2. **SSH 鍵の用意**

   - `ml-gates` から各 ML マシンの `mlgate` ユーザーおよび管理ユーザー `gop` へ接続する Ed25519 鍵を作成し、`config/prod.toml` の `ssh.private_key_path`（`/etc/ml-gates/ssh/id_ed25519`）と `ssh.known_hosts_path` に配置します。

3. **設定検証と単発テスト**

   ```bash
   set -a && source /etc/ml-gates/env && set +a
   /opt/ml-gates/.venv/bin/mlgatectl check-config --env prod
   /opt/ml-gates/.venv/bin/ml-gates --env prod --once
   ```

4. **`systemd` サービスの有効化**

   - `provision/templates/ml-gates.service` を `/etc/systemd/system/ml-gates.service` に配置して起動します。

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now ml-gates.service
   sudo systemctl status ml-gates.service
   ```

   `ml-gates` デーモンは Discord Bot と並行して 1 分・5 分・1 時間・7 日の定期ループを実行します。

______________________________________________________________________

## ステップ 4: 実 ML マシンの調査と受け入れ

1. **ハードウェア・OS インベントリ収集**

   ```bash
   python3 provision/inventory_probe.py 192.168.200.21 192.168.200.22 > inventory.json
   ```

   出力された `inventory.json` を確認し、OS（`debian`）・GPU ベンダ（`nvidia` / `amd` / `none`）・GPU 枚数・NIC・ディスクを確認します。

2. **`machines.yaml` への登録と git 反映**

   - 実機情報を `machines.yaml` に追記して commit & push します（`display`: `nvidia` または `igpu`、リモートデスクトップ対象機には `tags: [remote-desktop]` を付与）。
   - `ml-gates` 側へマシン定義を取り込みます。

   ```bash
   /opt/ml-gates/.venv/bin/mlgatectl --env prod machine sync
   ```

3. **マシンの受け入れ（オンボーディング）**

   ```bash
   /opt/ml-gates/.venv/bin/mlgatectl --env prod machine onboard <machine-name>
   ```

   - ステップ 8 で Tailscale ログイン URL（`https://login.tailscale.com/...`）が出力されたらブラウザで開いて承認し、同じ `machine onboard <machine-name>` を再実行します（全ステップ冪等のため途中から再開し、`state = active` になります）。
   - あるいは Tailscale Admin Console でデバイス登録済みの場合は `--ts-device-id <device-id>` を渡して完了できます。

4. **レジストリ復旧後のアカウント突合（必要時）**

   - DB リストア後や手作業復旧後にマシン側の `mlgate accounts` とレジストリを突き合わせる場合は次を実行します。

   ```bash
   /opt/ml-gates/.venv/bin/mlgatectl --env prod machine reconcile-accounts
   ```

______________________________________________________________________

## ステップ 5: Proxmox 上での E2E 検証

本番導入前や大きな仕様変更時は、隔離ネットワーク（`192.168.250.0/24`）上の使い捨て Proxmox VE で結合試験（シナリオ 1–15）を通します。詳細は [`specs/07_test_environment.md`](../specs/07_test_environment.md) を参照してください。

```bash
# 初回のみ: Proxmox 自動インストールとベースイメージ作成
make pve-base

# 使い捨て Proxmox 起動 -> OpenTofu で VM 5 台作成 -> mlgatectl sync
make e2e-up

# ML_GATES_E2E=1 ML_GATES_ENV=test で結合試験シナリオを実行
make e2e-test

# ログを artifacts/logs/ に退避し差分ディスクを破棄
make e2e-down
```

______________________________________________________________________

## 採用している推奨デフォルト値一覧

`specs/` 内の未決事項に対して採用した既定値です。本番導入前に運用方針と一致するか確認してください。

| 項目                             | 採用した既定値                                                                            | 参照・根拠                                                               |
| -------------------------------- | ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| NVIDIA ドライバブランチ          | ブランチ `580`（`git.nvidia_driver_branch = "580"`）                                      | `specs/10_machine_onboarding.md` §5.1（CUDA 13 コンテナ対応下限）        |
| `booked` / `expiring` DM 通知    | 有効、`notify.expiring_before = "1h"`                                                     | `specs/02_user_management_spec.md` §7.4, §10.1, §19                      |
| `ml-user` ロール剥奪時の占有扱い | 新規 Discord コマンドは即時拒否、マシン側の占有は期限まで維持                             | `specs/02_user_management_spec.md` §19（マシン側状態が正本）             |
| Tailscale 共有の取り消し         | API `DELETE /api/v2/device-invites/{id}` + `#ml-admin` に `[済み]` ボタン付き手動確認通知 | `specs/02_user_management_spec.md` §11, `specs/05_discord_spec.md` §4    |
| Docker ソケット監査              | `provision/deploys/docker.py` で `/var/run/docker.sock` に `auditd` ルールを設定          | `specs/02_user_management_spec.md` §8.3, `specs/08_security_notes.md` §6 |
| `ml-gates` 起動方式              | `provision/templates/ml-gates.service`（`systemd`）で Bot と定期スケジューラを起動        | `mlgate_adapters.daemon:main`                                            |
