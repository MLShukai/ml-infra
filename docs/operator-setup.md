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

1. **開発者モードの有効化（ID 取得の準備）**

   - Discord クライアント左下の歯車（**ユーザー設定**）→ **詳細設定** → **開発者モード** を **ON** にします。
   - 有効化すると、サーバーアイコン・ロール名・チャンネル名・メッセージを右クリックして **「ID をコピー」**（または「メッセージリンクをコピー」）できるようになります。取得した各 ID は後の `/etc/ml-gates/env` または `config/prod.toml` で使います。

2. **ロール作成**

   - 対象サーバー名をクリック → **サーバー設定** → **ロール** → **ロールを作成** から以下の 2 ロールを作成します。
     - `ml-user`: 一般利用者ロール
     - `ml-admin`: 管理者ロール
   - それぞれのロール名を右クリック → **ID をコピー** でロール ID（`MLGATES_DISCORD__ROLE_USER` / `MLGATES_DISCORD__ROLE_ADMIN`、および Alertmanager 用の `DISCORD_ROLE_ADMIN_ID`）を控えます。

3. **チャンネル作成と閲覧・投稿権限マトリクス**

   - 以下の 5 つのテキストチャンネルを作成し、各チャンネルの **チャンネルの編集（歯車）** → **権限** で `@everyone`・`ml-user`・`ml-admin`・Bot（招待後に Bot ロールまたは Bot メンバーを追加）の権限を次の表どおり設定します。

   | チャンネル     | `@everyone` | `ml-user`         | `ml-admin`        | Bot                                                                            | 用途                                                                        |
   | -------------- | ----------- | ----------------- | ----------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------- |
   | `#ml-status`   | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可 / メッセージ管理可 | 全マシン状態の常設ボード（UI 付き）・`/status` 等実行（通常投稿は自動削除） |
   | `#ml-activity` | 閲覧不可    | 閲覧可 / 送信拒否 | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可                                             | 占有・予約・明け渡し・メンテナンス・パッケージ追加の履歴                    |
   | `#ml-general`  | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | 通常の連絡・相談・雑談・利用案内ピン留め・コマンド実行                      |
   | `#ml-admin`    | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | パッケージ承認待ち・管理者操作監査・削除予定・git 同期結果                  |
   | `#ml-alerts`   | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可（Alertmanager は Webhook）                  | マシン応答なし・NAS・バックアップ・パッケージ同期の異常                     |

   - **権限設定の要点**:
     - 全チャンネルで `@everyone` の **チャンネルを見る**（`View Channels`）を **✕（拒否）** にし、許可するロールのみ **✓（許可）** にします。
     - `#ml-status` では利用者が `/status` などのスラッシュコマンドを実行できるよう `ml-user` / `ml-admin` の **メッセージを送信**（`Send Messages`）を **✓（許可）** にし、Bot に **メッセージの管理**（`Manage Messages`）を付与します（人間の通常テキスト投稿は Bot が自動削除し、常設ボードを維持します）。
     - `#ml-activity` では `ml-user` / `ml-admin` の **メッセージを送信**（`Send Messages`）を **✕（拒否）** にし、Bot のみ **✓** にします。
     - `#ml-alerts` では `ml-admin` の **メッセージを送信** を **✕** にし、Bot のみ **✓** にします（Alertmanager からの通知は後述の Webhook 経由で投稿されます）。
   - 各チャンネルを右クリック → **ID をコピー** でチャンネル ID（`MLGATES_DISCORD__CHANNEL_*`）を控えます。サーバーアイコン右クリック → **ID をコピー** でギルド ID（`MLGATES_DISCORD__GUILD_ID`）も控えます。

4. **`#ml-alerts` の Webhook 作成**

   - `#ml-alerts` の **チャンネルの編集** → **連携サービス** → **ウェブフック** → **新しいウェブフック** をクリックします。
   - 名前（例: `ml-alerts-alertmanager`）を設定し、**ウェブフック URL をコピー** して `DISCORD_ALERT_WEBHOOK_URL` として控えます。

5. **Discord Developer Portal でのアプリケーション & Bot 作成と招待**

   - [Discord Developer Portal](https://discord.com/developers/applications) を開き、**New Application** からアプリケーション（例: `ml-gates`）を作成します。
   - 左メニュー **Bot** を開き、**Reset Token** を押して表示された Bot トークンをコピーします（`DISCORD_TOKEN` として使用。再表示できないため安全な場所へ保管してください）。
   - 同じ **Bot** ページの **Privileged Gateway Intents** セクションで **Server Members Intent**（`intents.members = True`）を **ON** にして **Save Changes** を押します（`ml-admin` / `ml-user` ロール同期に必須）。
   - 左メニュー **OAuth2** → **URL Generator** を開きます:
     - **SCOPES**: `bot` と `applications.commands` にチェックを入れます。
     - **BOT PERMISSIONS**: `View Channels`（チャンネルを見る）、`Send Messages`（メッセージを送信）、`Manage Messages`（メッセージの管理、`#ml-status` の通常投稿自動削除用）、`Embed Links`（埋め込みリンク）、`Read Message History`（メッセージ履歴を読む、`#ml-status` の常設メッセージ更新用）にチェックを入れます。
   - 画面下部に生成された **GENERATED URL** をブラウザで開き、対象サーバーを選択して Bot を招待します。招待後、手順 3 の各チャンネル権限で Bot ロール／メンバーの許可を確認してください。

6. **スラッシュコマンドの実行制限**

   - 対象サーバーの **サーバー設定** → **連携サービス** → 招待した Bot 名 を開きます。
   - **コマンド** 一覧から管理者専用コマンド（`/delete`、`/restore`、`/config`、`/package add`、`/package remove`、`/maintenance`）について、`@everyone` と `ml-user` を拒否し、`ml-admin` ロールのみ実行許可に設定します（Bot 側でも二重にロール検査を行います）。

7. **利用者向け案内のピン留め**

   - [`specs/12_user_guide.md`](../specs/12_user_guide.md) の案内本文を `#ml-general` に投稿し、投稿メニューから **メッセージをピン留め** します。
   - その投稿を右クリック → **メッセージリンクをコピー** で URL（`https://discord.com/channels/<guild_id>/<channel_id>/<message_id>`）を取得し、`MLGATES_DOCS__USER_GUIDE_URL`（または `config/prod.toml` の `[docs] user_guide_url`）に設定します。設定すると、初回 `/request` 時の DM に案内リンクが自動で添えられます。

8. **秘密情報と環境変数 (`/etc/ml-gates/env`) の設定**

   - `/etc/ml-gates/env`（`chmod 600`）に秘密情報および環境上書きを記述します。`config/prod.toml` に秘密情報を書いてはいけません。

   ```bash
   ML_GATES_ENV=prod

   # Secrets (never commit to git or config/*.toml)
   DISCORD_TOKEN=<bot-token>
   TS_OAUTH_CLIENT_ID=<tailscale-oauth-client-id>
   TS_OAUTH_CLIENT_SECRET=<tailscale-oauth-client-secret>
   RESTIC_PASSWORD=<restic-repo-password>

   # Alertmanager webhook & admin mention role
   DISCORD_ALERT_WEBHOOK_URL=<alerts-webhook-url>
   DISCORD_ROLE_ADMIN_ID=<ml-admin-role-id>

   # Discord IDs (or set in deployed config/prod.toml [discord])
   MLGATES_DISCORD__GUILD_ID=<guild-id>
   MLGATES_DISCORD__ROLE_USER=<ml-user-role-id>
   MLGATES_DISCORD__ROLE_ADMIN=<ml-admin-role-id>
   MLGATES_DISCORD__CHANNEL_STATUS=<ml-status-channel-id>
   MLGATES_DISCORD__CHANNEL_ACTIVITY=<ml-activity-channel-id>
   MLGATES_DISCORD__CHANNEL_GENERAL=<ml-general-channel-id>
   MLGATES_DISCORD__CHANNEL_ADMIN=<ml-admin-channel-id>
   MLGATES_DISCORD__CHANNEL_ALERTS=<ml-alerts-channel-id>
   MLGATES_DOCS__USER_GUIDE_URL=<pinned-guide-message-url>
   ```

   `config/prod.toml` の `[discord]` または `MLGATES_DISCORD__*` 環境変数のいずれかで ID を指定できます。`[tailscale]`、`[paths]`、`[backup]`、`[git]` の各項目も本番環境に合わせて確認してください。

______________________________________________________________________

## ステップ 2: Tailscale OAuth・NAS・`restic` バックアップ

1. **Tailscale `tailnet` 名の確認と OAuth クライアント作成**

   - **Tailnet 名の確認**: [Tailscale Admin Console の DNS ページ](https://login.tailscale.com/admin/dns) 上部に表示される **Tailnet name**（例: `xxxx.ts.net`）を確認します。Tailscale に参加済みの管理端末から次のコマンドでも確認できます。

     ```bash
     tailscale status --json | jq -r .MagicDNSSuffix
     ```

     取得した値を `config/prod.toml` の `[tailscale] tailnet`（または環境変数 `MLGATES_TAILSCALE__TAILNET`）に設定します。

   - **OAuth クライアント作成**: Tailscale Admin Console → **Settings** → **OAuth clients** からクライアントを発行し、`devices:core`（write）および `device_invites` 相当のスコープを付与します。

   - 発行された `TS_OAUTH_CLIENT_ID` と `TS_OAUTH_CLIENT_SECRET` を `/etc/ml-gates/env` に設定します。

   - 設定後、`mlgatectl check-tailscale`（JSON 出力は `--json`）で OAuth トークン取得・デバイス一覧・招待権限（`device_invites`）の疎通を確認できます。

     ```bash
     mlgatectl check-tailscale --env prod --json
     ```

2. **UGREEN NAS NFS エクスポート確認と 2 ルール設定・`/nas-admin` マウント**

   - `ml-gates` ホスト等から UGREEN NAS（`192.168.200.11`）の NFS エクスポートを確認し、`/volume1/public` が公開されていることを確かめます。

     ```bash
     showmount -e 192.168.200.11
     ```

   - UGREEN NAS 管理画面（**共有フォルダ** → `/volume1/public` → **NFS 権限**）で、同一共有フォルダ `/volume1/public` に対して次の **2 ルール** を設定します（ML マシンの個人ディレクトリ権限を保護しつつ、`ml-gates` だけが `/nas-admin/users/<user>` の `chown` を行えるようにするため）。

     1. **ML マシン・一般セグメント向けルール**: クライアント `192.168.200.0/24` / 権限 **読み書き** / Squash: **`root_squash`**（すべてのユーザーを匿名にしない・root を guest/nobody にマップ）
     2. **`ml-gates` 専用ルール**: クライアント `192.168.200.2`（`ml-gates`） / 権限 **読み書き** / Squash: **`no_root_squash`**（Squash なし）

   - `ml-gates` ホストで `192.168.200.11:/volume1/public` を `/nas-admin` にマウントし（`/etc/fstab` にも永続化）、`config/prod.toml` の既定値（`paths.nas_export = "192.168.200.11:/volume1/public"`、`paths.nas_admin_root = "/nas-admin"`）と一致させます。

     ```bash
     sudo mkdir -p /nas-admin
     sudo mount -t nfs -o vers=3 192.168.200.11:/volume1/public /nas-admin
     ```

   - `mlgatectl machine onboard` を実行すると、`provision/deploys/nas.py` が各 ML マシンへ `paths.nas_export`（`192.168.200.11:/volume1/public`）の `/nas` 自動マウントを構成し、あわせて `/etc/mlgate/storage.json` に共有 NAS リンク（`nas` → `/nas/users/{user}`、`datasets` → `/nas/datasets`、`managed_local: false`）を書き出します。これにより、`mlgate account-create` 時に各利用者の `~/nas`・`~/datasets` シンボリックリンクが自動作成されます。

   - 共有データセットディレクトリ `/nas-admin/datasets`（ML マシン側からは `/nas/datasets`）は `root:mlusers`・モード `3775` とし、全 ML マシンと `ml-gates` で同一の数値 GID（`gid 19999`）に揃えます（NFSv3 の `sec=sys` はグループ名ではなく数値 GID で権限判定するため）。`provision/deploys/mlgate.py` は各 ML マシンの `mlusers` グループを `MLUSERS_GID = 19999`（利用者 UID 帯域 `20000..59999` の直前）で固定して作成するため、`ml-gates` 側でも `groupadd -g 19999 mlusers` 等で同じ `gid 19999` を割り当ててください。

     ```bash
     sudo groupadd -g 19999 mlusers
     sudo mkdir -p /nas-admin/users /nas-admin/datasets
     sudo chown root:mlusers /nas-admin/datasets
     sudo chmod 3775 /nas-admin/datasets
     ```

3. **`restic` ローカル & 遠隔 SFTP バックアップの初期化**

   - バックアップ専用の Ed25519 SSH 鍵を生成します（パスフレーズなし、`chmod 600`）。

     ```bash
     sudo mkdir -p /etc/ml-gates/ssh
     sudo ssh-keygen -t ed25519 -N "" -f /etc/ml-gates/ssh/backup_sftp_ed25519 -C "mlgate-backup"
     sudo chmod 600 /etc/ml-gates/ssh/backup_sftp_ed25519
     ```

   - 生成した公開鍵（`/etc/ml-gates/ssh/backup_sftp_ed25519.pub`）を遠隔バックアップ先 `geson@100.108.249.10` の `~/.ssh/authorized_keys` に登録します（可能であれば `command="internal-sftp",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty` や `ForceCommand internal-sftp` で SFTP 専用に制限してください）。

   - ローカル NAS（`/nas-admin/backup/ml-gates`）と遠隔 SFTP（`sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup`）の 2 系統の `restic` リポジトリを初期化します。

     ```bash
     export RESTIC_PASSWORD='<restic-repo-password>'
     restic -r /nas-admin/backup/ml-gates init
     restic -r sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup \
       -o "sftp.args=-i /etc/ml-gates/ssh/backup_sftp_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" init
     ```

   - `config/prod.toml` では `[backup] local_repo = "/nas-admin/backup/ml-gates"`、`[backup] remote_repo = "sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup"`、`[ssh] backup_sftp_key_path = "/etc/ml-gates/ssh/backup_sftp_ed25519"` が既定で設定されています。

   - **重要（鍵とパスワードの外部退避）**: `RESTIC_PASSWORD` と SSH 秘密鍵 `/etc/ml-gates/ssh/backup_sftp_ed25519` を紛失すると、全バックアップから復号・取得できなくなります。必ずパスワードマネージャーや安全なオフライン媒体にも控えを保管してください。

   - バックアップ成功時刻は `paths.backup_textfile_path`（既定: `/var/lib/prometheus/node-exporter/mlgate_backup.prom`）に書き出され、`BackupStale` アラートで監視されます。

4. **Prometheus / Alertmanager**

   - `provision/templates/prometheus.yml.j2` と `provision/templates/alertmanager.yml.j2` を基に設定を配置します。
   - `ml-gates` からルール更新後に `POST http://127.0.0.1:9090/-/reload`（`prometheus.reload_url`）を呼び出せるよう、Prometheus 起動引数（例: `/etc/default/prometheus` の `ARGS`）に `--web.enable-lifecycle` を必ず付与してください。
   - Alertmanager 側には `DISCORD_ALERT_WEBHOOK_URL` と `DISCORD_ROLE_ADMIN_ID`（`MachineDown` 発生時の `<@&...>` メンション用）を渡します。

______________________________________________________________________

## ステップ 3: `ml-gates` のデプロイ

1. **リポジトリ配置と依存インストール**

   ```bash
   sudo mkdir -p /opt/ml-gates /etc/ml-gates/ssh /var/lib/ml-gates/snapshot
   sudo git clone https://github.com/MLShukai/ml-infra.git /etc/ml-gates/ml-infra
   cd /opt/ml-gates
   sudo uv venv .venv --python 3.12
   sudo UV_PROJECT_ENVIRONMENT=/opt/ml-gates/.venv uv sync --project /etc/ml-gates/ml-infra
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
   - サブ SSD に `/home` を置く場合や、追加 HDD/SSD を各利用者の `~/<name>` として公開する場合は、マシン定義に任意の `storage:` セクションを追加します（物理マシンではドライブ名ズレを防ぐため `/dev/disk/by-id/...` の指定を推奨します）。なお `nas` と `datasets` は `~/nas`・`~/datasets` 用の予約語のため `storage.volumes` の `name` には指定できません。
     - `storage.home`: `{ device: /dev/disk/by-id/..., fstype: ext4 }`（`/home` 用サブ SSD。既存の `/home/<admin_user>/.ssh/authorized_keys` 等を `/run/mlgate-home-stage` 経由でコピーしてから切り替えるため SSH 鍵が失われず、すでに別ディスクが `/home` にマウント済みの場合は二重マウントを防ぐため中断します）
     - `storage.volumes`: `[{ name: archive, device: /dev/disk/by-id/..., mountpoint: /mnt/archive, fstype: ext4 }]`（`mountpoint` 既定値は `/mnt/<name>`。受け入れ時に `<mountpoint>/users` と統一形式の `/etc/mlgate/storage.json` を構成します。`mlgate account-create` は `managed_local: true` のボリュームに対して `0700` の個人ディレクトリと `~/<name>` シンボリックリンクを自動作成し、`managed_local: false` の `nas`・`datasets` に対してはリンクのみ作成します。`wipe` / `account-purge` は `managed_local: true` のディレクトリのみ削除し、`/nas/users/<user>` と `/nas/datasets` は保持します）
     - 受け入れ処理は OS ルート／`/boot`／`/boot/efi`／スワップと共有するブロックデバイスへの操作を拒否し、`blkid` で未フォーマット時のみ `mkfs` を実行する（異なるファイルシステムが残っている場合は上書きせず停止）うえで `UUID=` と `nofail` 付きで `/etc/fstab` に永続化します。`alerts/mlgate.rules.yml` の `DiskUsageHigh` も `/|/home|/mnt/.*` を監視します。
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

本番導入前や大きな仕様変更時は、隔離ネットワーク（`192.168.250.0/24`）上の使い捨て Proxmox VE で結合試験（シナリオ 1–16、仮想追加ディスク `scsi1` 上での `storage.volumes` 検証を含む）を通します。詳細は [`specs/07_test_environment.md`](../specs/07_test_environment.md) を参照してください。

```bash
# 初回のみ: Proxmox 自動インストールとベースイメージ作成
just pve-base

# 使い捨て Proxmox 起動 -> OpenTofu で VM 5 台作成 -> mlgatectl sync
just e2e-up

# ML_GATES_E2E=1 ML_GATES_ENV=test で結合試験シナリオを実行
just e2e-test

# ログを artifacts/logs/ に退避し差分ディスクを破棄
just e2e-down
```

ホストに `just` がある場合は、`justfile` が `compose.e2e.yaml` の `e2e` コンテナへ自動的に委譲します。ホストに `just` がない場合は、コンテナ内の `just` を使って次のように実行できます（`e2e-up`〜`e2e-down` は QEMU を維持するためコンテナを起動した状態で `exec` します）。

```bash
docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base

docker compose -f compose.e2e.yaml up -d --build e2e
docker compose -f compose.e2e.yaml exec -T e2e just e2e-up
docker compose -f compose.e2e.yaml exec -T e2e just e2e-test
docker compose -f compose.e2e.yaml exec -T e2e just e2e-down
docker compose -f compose.e2e.yaml down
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
