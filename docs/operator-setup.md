# 運用者セットアップガイド (`ml-infra`)

`ml-gate` コントロールプレーン（`192.168.200.2`）、`ml-smb` Samba ゲートウェイ（`192.168.200.3`）、および単体 Proxmox VE GPU ノード群（`192.168.200.20–199`）の本番構築・運用手順です。

> *設計の詳細は [`specs/`](../specs/)、日常の開発検証は `compose.dev.yaml`（`docker compose -f compose.dev.yaml exec dev just run`）で行います。*

> ⚠️ **本番隔離と秘密情報の原則**
>
> - `dev` および `test`（`192.168.248.0/22`）から本番セグメント（`192.168.200.0/22`）・本番 Discord・本番 Tailnet・本番 NAS に接続しないでください。
> - トークン・OAuth 認証情報・パスワード・SSH 秘密鍵・PVE API トークンは **git や `config/*.toml` に書かず**、`/etc/ml-gate/` 配下の `0600` ファイルのみで管理します。

______________________________________________________________________

## 1. `ml-gate` コントロールプレーンの構築

*段階的・冪等な [`install.sh`](../install.sh) と `just gate-*` を使い、Discord 設定を最後に回して基盤から順に構築します。*

1. **ブートストラップ実行（`./install.sh` / `just gate-bootstrap`）**

   `ml-gate` ホスト（Debian 13 Trixie）に一般ユーザー（`sudo` 可）でログインし、**`sudo` を付けずに**実行します（*特権操作のみ内部で `sudo` を呼び出します*）。

   ```bash
   git clone https://github.com/MLShukai/ml-infra.git
   cd ml-infra
   ./install.sh
   ```

<details>
<summary>ブートストラップで実行される 5 ステージの内訳</summary>

1. `preflight`: 非 root・Debian 13（`trixie`）・`tailscale status` と Subnet Router 経路を確認
2. `packages`: `just`・`jq`・`nfs-common`・`prometheus`・`prometheus-alertmanager`・`prometheus-node-exporter`・`restic`・`sqlite3`・`vim` 等を導入
3. `python`: `uv` 導入、`/opt/ml-gate/.venv`（Python 3.12）同期、`/etc/ml-gate/ml-infra` リンク・`/var/lib/ml-gate/snapshot` 作成
4. `keys`: `/etc/ml-gate/ssh/id_ed25519`（制御用）と `/etc/ml-gate/ssh/backup_sftp_ed25519`（バックアップ用）を生成
5. `env`: `/etc/ml-gate/env` と `/etc/ml-gate/discord.{dev,prod}.env`（すべて `0600`）を未作成時のみ生成（*既存上書きなし*）

</details>

> ⚠️ **鍵とパスワードの外部退避**: `RESTIC_PASSWORD`、`/etc/ml-gate/ssh/backup_sftp_ed25519`、`/etc/ml-gate/env` を紛失するとバックアップを復号できなくなります。必ず安全なオフライン媒体等に控えを保管してください。

2. **Tailscale `tailnet` 名・OAuth・Subnet Router の設定**

   - **Tailnet 名**: [Admin Console の DNS ページ](https://login.tailscale.com/admin/dns) 上部の **Tailnet name**（例: `tail070ef0.ts.net`）を確認し、`config/prod.toml` の `[tailscale] tailnet`（または `MLGATE_TAILSCALE__TAILNET`）と一致させます（CLI 確認: `tailscale status --json | jq -r .MagicDNSSuffix`）。
   - **OAuth クライアント**: **Settings → OAuth clients** で `policy_file`（write。`devices:core:read`・`devices:posture_attributes` を含む）と `users` スコープを付与して発行します。
     > *OAuth クライアントは `user-invites` API 非対応（404）のため、Tailnet 未参加者が `/register` した場合は `#admin` 通知に従い **Users → Invite external users** から手動招待します。*
   - **Subnet Router（VM 専用帯のみ広報）**: インフラ帯 `192.168.200.0/24` は広報せず、VM 専用帯のみを広報し Admin Console（**Machines → `ml-gate` → Edit route settings**）で承認します。
     ```bash
     sudo tailscale up --advertise-routes=192.168.201.0/24,192.168.202.0/24,192.168.203.0/24
     ```

<details>
<summary>任意: DERP リレー回避・Direct 接続の安定化（UDP ポート開放 / MAP-E）</summary>

クライアントが Docker ゲートウェイや Symmetric NAT 配下の場合、上流ルーターで `ml-gate`（`192.168.200.2`）向けに UDP ポートを 1 つ静的 NAT 開放し、`/etc/default/tailscaled` の `PORT` を揃えて `sudo systemctl restart tailscaled` すると Direct 接続が安定します（MAP-E 環境の RTX1300 等では `show nat descriptor address <N>` の範囲内で `nat descriptor masquerade static <N> 1 192.168.200.2 udp <PORT>` を設定。未設定・ポート変更時も自動で DERP へフォールバックします）。

</details>

3. **`/etc/ml-gate/env` の編集（Discord 以外を先行入力）**

   `sudo vim /etc/ml-gate/env` で `TS_OAUTH_CLIENT_ID`・`TS_OAUTH_CLIENT_SECRET`・`RESTIC_PASSWORD`・`PVE_ADMIN_PASSWORD` を設定します。

   > *Discord 設定前は `DISCORD_TOKEN=pending-discord-setup` のまま以降のステージを進められます。*

______________________________________________________________________

## 2. `ml-smb`・NAS バックアップ・監視の構成

1. **UGREEN NAS 上への `ml-smb` コンテナ展開（`192.168.200.3`）**

   UGREEN DXP4800 Plus（`.200.11`）で [`provision/smb_container/compose.smb.yaml`](../provision/smb_container/compose.smb.yaml) を起動します（macvlan 10GbE 直結・Btrfs ボリュームで `users` と `datasets` の日次スナップショットを有効化）。

   ```bash
   # UGREEN NAS 上で実行（MACVLAN_PARENT は 10GbE NIC 名に合わせる）
   cd provision/smb_container
   ML_SMB_AUTHORIZED_KEYS="$(cat /path/to/ml-gate-id_ed25519.pub)" \
   MACVLAN_PARENT=eth0 \
     docker compose -f compose.smb.yaml up -d --build
   ```

   > *永続マウント（`/var/lib/samba/private`・`/etc/samba`・`/var/lib/ml-smb`）と別名 SSH デーモン（`/usr/local/sbin/ml-smb-ctl`）により UGOS 側の影響を受けずに維持されます。同梱サイドカー `ml-smb-updater` は CI 通過＋変更時のみ自動更新・失敗時は自動ロールバックします（無効化: `ML_SMB_AUTO_UPDATE=false`、即時適用: `docker exec ml-smb-updater python3 /usr/local/bin/updater.py --once --force`）。*

2. **バックアップ用 NFS マウント（`just gate-nas`）**

   NAS 管理画面（**共有フォルダ → `/volume1/public` → NFS 権限**）で `ml-gate`（`192.168.200.2`）に **読み書き / Squash: `no_root_squash`** を設定し、`ml-gate` で実行します（*VM の `~/nas`・`~/datasets` は `ml-smb` 経由の SMB3 認証のため GPU ノード・VM への NFS 権限は不要*）。

   ```bash
   just gate-nas
   ```

3. **遠隔 SFTP と `restic` 2 拠点バックアップ初期化（`just gate-backup-init`）**

   `/etc/ml-gate/ssh/backup_sftp_ed25519.pub` を遠隔バックアップ先（`config/prod.toml` 既定: `geson@100.108.249.10`）の `~/.ssh/authorized_keys`（可能なら `ForceCommand internal-sftp`）へ登録してから実行します。

   ```bash
   just gate-backup-init
   ```

   > *1 時間周期ジョブが SQLite スナップショット（`/var/lib/ml-gate/snapshot/registry.db`）と `/etc/ml-gate/` の状態ファイル（`pve-tokens.json`・`smb-users.json`）をローカル（`/nas-admin/backup/ml-gate`）と遠隔 SFTP へ暗号化保存し、`paths.backup_textfile_path`（既定 `/var/lib/prometheus/node-exporter/mlgate_backup.prom`）に成功時刻を出力します（`BackupStale` で監視）。*

4. **監視スタック構成（`just gate-monitoring`）**

   Prometheus の既定 TSDB 保存先は `/var/lib/prometheus/metrics2`（保持 `2d`・容量上限 `1GB`、`PROMETHEUS_TSDB_RETENTION_SIZE` で変更可）です。USB SSD 起動の Raspberry Pi を含め通常はそのまま実行します。

   ```bash
   just gate-monitoring
   ```

   > *microSD 起動で書き込み寿命を避けたい場合は、外付け USB SSD 等の専用マウントを `PROMETHEUS_TSDB_PATH` に指定してください。`/run`（RAM の 20% で systemd/`journald` と共有される `tmpfs`）への直接配置は、TSDB compaction の領域事前確保で枯渇し Prometheus と `journald` が停止する恐れがあるため非推奨です。*
   > *`DISCORD_ALERT_WEBHOOK_URL` が空の間も Alertmanager は no-op レシーバ構成で起動するため、Discord 設定前に監視を立ち上げられます。*

5. **健全性の一括確認（`just gate-check`）**

   ```bash
   just gate-check
   ```

______________________________________________________________________

## 3. Proxmox VE ノードの無人導入と受け入れ・取り外し

1. **共通インストール USB と無人 OS 導入**

   `just pve-iso`（`http://192.168.200.2:8880/pve-install` 埋め込み）で共通 ISO を作成します。BIOS 設定・未知 MAC（`404`）から本インストール（`200`）・自動受け入れ（`POST /pve-firstboot`）までの手順は [`docs/os-install.md`](os-install.md) を参照してください。

2. **`machines.yaml` の同期（`just ctl node sync`）**

   `#admin` に通知された MAC・ディスク情報を元に [`machines.yaml`](../machines.yaml) の `nodes:` を更新し、commit & push 後に同期します（`just ctl` は `/etc/ml-gate/env` 読み込み済み `mlgatectl` のラッパー）。

   ```bash
   vim machines.yaml
   just ctl node sync
   ```

3. **ノード受け入れ（`POST /pve-firstboot` または手動 `onboard`）**

   無人導入後は `POST /pve-firstboot` で自動受け入れが走ります。既存ノードや途中再開時は手動実行します（*全ステップ冪等*）。

   ```bash
   just ctl node onboard <node-name>
   ```

4. **再インストールロック解除・ノード取り外し**

   - **誤消去ロック解除**: 初回 `200` で `install_locked = 1` となり以降は `403` で保護されます。意図的な再導入時のみ解除します。
     ```bash
     just ctl node unlock-install <node-name>
     ```
   - **ノード取り外し**: `machines.yaml` から削除（または `retire: true`）して `node sync` するか直接実行します（残存 VM が 0 台になると自動で `retired` 化）。
     ```bash
     just ctl node retire <node-name>
     ```

5. **ベースイメージ（Debian 13 VM テンプレート）の定期・手動リビルド**

   `config/prod.toml` の `[templates]`（既定: `auto_rebuild_enabled = true`、`rebuild_hour_utc = 19` = JST 04:00 台）および `/config` の `templates.rebuild_interval`（既定 `7d`、`0` で無効）に従い、無停止で新世代テンプレート（`9000`〜`9099`）を構築・切替し、不要になった旧世代を自動回収します。緊急時は手動で即時実行できます。

   ```bash
   just ctl node rebuild-templates <node-name>
   just ctl node rebuild-templates --all
   ```

______________________________________________________________________

## 4. Discord 設定と `ml-gate.service` 有効化（最終ステップ）

1. **開発者モード ON とロール作成**

   - Discord **ユーザー設定 → 詳細設定 → 開発者モード** を **ON**。
   - **サーバー設定 → ロール** で **`ml-user`** と **`ml-admin`** を作成し、ID をコピーします。

2. **チャンネル作成と権限マトリクス**

   | チャンネル  | `@everyone` | `ml-user`         | `ml-admin`        | Bot                                                                            | 用途                                                                    |
   | ----------- | ----------- | ----------------- | ----------------- | ------------------------------------------------------------------------------ | ----------------------------------------------------------------------- |
   | `#readme`   | 閲覧不可    | 閲覧可 / 送信拒否 | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可 / メッセージ管理可 | 最小案内（`docs/discord-readme.md` を 5 分周期で自動同期）              |
   | `#status`   | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可 / メッセージ管理可 | 全ノード常設ボード・コマンド実行（*人間の通常投稿は自動削除*）          |
   | `#activity` | 閲覧不可    | 閲覧可 / 送信拒否 | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可                                             | VM 作成・起動・予約・停止・破棄・メンテナンス履歴                       |
   | `#general`  | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | 連絡・相談・雑談・利用案内ピン留め・コマンド実行                        |
   | `#admin`    | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | 利用者登録・無人導入・監査ログ・git 同期結果                            |
   | `#alerts`   | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可（Webhook 含む）                             | `NodeDown`・`NodeStorageHigh`・`GpuTemperatureHigh`・`BackupStale` 通知 |

   > *全チャンネルで `@everyone` の「チャンネルを見る」を **✕** にします。設定後、各チャンネル ID とギルド ID をコピーします。*

3. **`#alerts` の Webhook 作成**

   - `#alerts` の **連携サービス → ウェブフック → 新しいウェブフック** で URL をコピーし、`DISCORD_ALERT_WEBHOOK_URL` として控えます（`NodeDown` は `MLGATE_DISCORD__ROLE_ADMIN` へメンション）。

4. **Developer Portal で Bot 作成・招待・コマンド権限制限**

   - [Developer Portal](https://discord.com/developers/applications) でアプリを作成し、**Bot** タブで **Token** を取得（*再表示不可のため安全に保管*）。
   - **Privileged Gateway Intents → Server Members Intent** を **ON** にして **Save Changes**（*ロール同期に必須*）。
   - **OAuth2 → URL Generator** で SCOPES に `bot`・`applications.commands`、BOT PERMISSIONS に `View Channels`・`Send Messages`・`Manage Messages`・`Embed Links`・`Read Message History` を選択して生成 URL からサーバーへ招待します。
   - 招待後、**サーバー設定 → 連携サービス → Bot** で `/delete`・`/restore`・`/config`・`/maintenance`・`/reboot` の利用を **`ml-admin` のみに制限**します。

5. **利用者案内リンクの取得（任意）**

   - `MLGATE_DISCORD__CHANNEL_README` 設定後、`just ctl tick --kind 5m`（または 5 分待機）で `#readme` に [`docs/discord-readme.md`](discord-readme.md) が自動投稿されます（[`specs/12_user_guide.md`](../specs/12_user_guide.md) を `#general` にピン留めしても可）。
   - 投稿されたメッセージリンクをコピーし、`MLGATE_DOCS__USER_GUIDE_URL` に設定すると初回 `/request` 時の DM に案内リンクが添えられます。

6. **Discord プロファイル設定・サービス起動・ワンコマンド切替**

   `/etc/ml-gate/discord.dev.env` と `/etc/ml-gate/discord.prod.env`（`0600`）にトークン・ID・Webhook を記入し、有効化します（*`/etc/ml-gate/env` 1 ファイルに直接書く単一構成も可*）。

<details>
<summary>discord.{dev,prod}.env の記入項目テンプレート</summary>

```bash
DISCORD_TOKEN=<bot-token>

MLGATE_DISCORD__GUILD_ID=<guild-id>
MLGATE_DISCORD__ROLE_USER=<ml-user-role-id>
MLGATE_DISCORD__ROLE_ADMIN=<ml-admin-role-id>
MLGATE_DISCORD__CHANNEL_STATUS=<status-channel-id>
MLGATE_DISCORD__CHANNEL_ACTIVITY=<activity-channel-id>
MLGATE_DISCORD__CHANNEL_GENERAL=<general-channel-id>
MLGATE_DISCORD__CHANNEL_README=<readme-channel-id>
MLGATE_DISCORD__CHANNEL_ADMIN=<admin-channel-id>
MLGATE_DISCORD__CHANNEL_ALERTS=<alerts-channel-id>
MLGATE_DOCS__USER_GUIDE_URL=<pinned-guide-message-url>

DISCORD_ALERT_WEBHOOK_URL=<alerts-webhook-url>
```

</details>

```bash
just gate-discord dev
just gate-monitoring
just gate-check
just gate-enable
```

> *稼働中の Discord 切替は `just gate-discord prod` / `dev` / `status` の 1 コマンドで完結します（トークン検証・`discord.env` 切替・`status_messages` クリア・Alertmanager 再起動・`ml-gate.service` 再起動を一括実行）。*

______________________________________________________________________

## 5. Proxmox 上での E2E 検証

隔離ネットワーク（`192.168.248.0/22`）上の使い捨て Proxmox VE で 10 シナリオの結合試験を実行できます（詳細: [`specs/07_test_environment.md`](../specs/07_test_environment.md)）。

```bash
just pve-base   # 初回のみ: Proxmox 自動インストールとベースイメージ作成
just e2e-up     # 使い捨て PVE 起動 -> t-gate / t-smb 作成 -> 受け入れ
just e2e-test   # 結合試験 10 シナリオを実行
just e2e-down   # ログを artifacts/logs/ に退避し差分ディスクを破棄
```

<details>
<summary>ホストに just がない環境での docker compose 直接実行例</summary>

```bash
docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base

docker compose -f compose.e2e.yaml up -d --build e2e
docker compose -f compose.e2e.yaml exec -T e2e just e2e-up
docker compose -f compose.e2e.yaml exec -T e2e just e2e-test
docker compose -f compose.e2e.yaml exec -T e2e just e2e-down
docker compose -f compose.e2e.yaml down
```

</details>

______________________________________________________________________

## 6. 採用している推奨デフォルト値

<details>
<summary>specs/ 設計方針に対する既定値一覧（クリックして展開）</summary>

| 項目                            | 採用した既定値                                                                                                                       | 参照                                                           |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------- |
| Proxmox ノード構成              | 単体 Proxmox VE 独立ノード群（Corosync なし）                                                                                        | `specs/01_resources.md` §1, `specs/08_core_tools.md`           |
| ゲスト VM ベース OS             | Debian 13 (Trixie) Generic Cloud Image（`default`/`desktop`）                                                                        | `specs/03_vm_templates.md` §1–2                                |
| `expiring` DM 通知              | 有効、`notify.expiring_before = "1h"`（*DM 不可時は `#general` に秘密情報なしで通知*）                                               | `specs/02_user_management_spec.md`, `specs/05_discord_spec.md` |
| Prometheus TSDB（Raspberry Pi） | 既定 `/var/lib/prometheus/metrics2`（USB SSD 推奨、microSD 時のみ `PROMETHEUS_TSDB_PATH` で外付け領域を指定）、保持 `2d`・上限 `1GB` | `specs/04_status_spec.md` §3.1, `install.sh`                   |
| `ml-gate` 起動方式              | `/etc/systemd/system/ml-gate.service`（`just gate-enable`）                                                                          | `mlgate_adapters.daemon:main`                                  |
| ベースイメージ定期リビルド      | 有効（`prod.toml`）、週 1 回（`7d`）、JST 04:00 台（UTC 19 時）                                                                      | `specs/03_vm_templates.md` §5, `config/prod.toml`              |

</details>
