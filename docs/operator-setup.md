# 運用者セットアップガイド (`ml-infra`)

このガイドは、`ml-gate` コントロールプレーン（Raspberry Pi / Debian 13 Trixie, `192.168.200.2`）、`ml-smb` Samba ゲートウェイコンテナ（`192.168.200.3`）、および単体 Proxmox VE GPU ノード群（`192.168.200.20–199`）を本番環境へ導入・運用するための手順をまとめたものです。設計の詳細仕様は [`specs/`](../specs/) を参照してください。

> **重要（本番隔離）**: 開発環境（`dev`）および結合試験（`test`, `192.168.248.0/22`）から本番セグメント（`192.168.200.0/22`）・本番 Discord・本番 Tailnet・本番 NAS に接続しないでください。

## 前提条件と開発コンテナ

日常の開発・検証は `compose.dev.yaml` の `dev` コンテナ内で行います（ホスト OS の Python 環境を汚しません）。

```bash
docker compose -f compose.dev.yaml up -d dev
docker compose -f compose.dev.yaml exec dev just run
```

本番環境では、段階的・冪等な [`install.sh`](../install.sh) と `just gate-*` / `just ctl` レシピを使って、**Discord 設定を最後のステップに回しつつ** OS パッケージ・Python 仮想環境・SSH 鍵・`ml-smb`・NAS バックアップ・監視・Proxmox ノード受け入れまで順に構築できます。秘密情報（トークン・OAuth 認証情報・パスワード・SSH 秘密鍵・PVE API トークン）は **git や `config/*.toml` に書かず**、環境変数ファイル（`/etc/ml-gate/env`、権限 `0600`）および `/etc/ml-gate/` 配下の `0600` ファイルのみで管理します。

______________________________________________________________________

## ステップ 1: `ml-gate` コントロールプレーンの構築と Tailscale / 秘密情報設定

1. **リポジトリ取得とブートストラップ（`./install.sh` / `just gate-bootstrap`）**

   - `ml-gate` ホスト（`192.168.200.2`、Debian 13 Trixie）に一般ユーザー（例: `gop`、`sudo` 権限あり）でログインし、`sudo` を付けずに `./install.sh`（または `just gate-bootstrap`）を実行します（特権操作のみ内部で `sudo` を呼び出します）。

   ```bash
   git clone https://github.com/MLShukai/ml-infra.git
   cd ml-infra
   ./install.sh
   ```

   - 引数なしの `./install.sh`（= `just gate-bootstrap`）は以下のステージを順に実行します。

     1. `preflight`: 非 root 実行・Debian 13（`trixie`）・`tailscale status` および Subnet Router 広報経路の確認
     2. `packages`: `apt-get` で `just`・`jq`・`nfs-common`・`prometheus`・`prometheus-alertmanager`・`prometheus-node-exporter`・`restic`・`sqlite3`・`vim` 等を導入
     3. `python`: `uv` 導入、`/opt/ml-gate/.venv`（Python 3.12）同期、`/etc/ml-gate/ml-infra` シンボリックリンク作成、`/var/lib/ml-gate/snapshot` 等の作成
     4. `keys`: `/etc/ml-gate/ssh/id_ed25519`（Proxmox ノード・`ml-smb` 制御用）および `/etc/ml-gate/ssh/backup_sftp_ed25519`（バックアップ専用）を生成して公開鍵を表示
     5. `env`: `/etc/ml-gate/env`（共通設定）および Discord 切替用プロファイル `/etc/ml-gate/discord.dev.env`・`/etc/ml-gate/discord.prod.env`（いずれも権限 `0600`）のテンプレートを未作成時のみ生成（既存ファイルは上書きしません）

   - **重要（鍵とパスワードの外部退避）**: `RESTIC_PASSWORD`、SSH 秘密鍵 `/etc/ml-gate/ssh/backup_sftp_ed25519`、および `/etc/ml-gate/env` を紛失すると、全バックアップから復号・復旧できなくなります。必ずパスワードマネージャーや安全なオフライン媒体にも控えを保管してください。

2. **Tailscale `tailnet` 名・OAuth クライアント・Subnet Router の設定**

   - **Tailnet 名の確認**: [Tailscale Admin Console の DNS ページ](https://login.tailscale.com/admin/dns) 上部に表示される **Tailnet name**（例: `tail070ef0.ts.net`）を確認し、`config/prod.toml` の `[tailscale] tailnet`（または環境変数 `MLGATE_TAILSCALE__TAILNET`）と一致させます。

     ```bash
     tailscale status --json | jq -r .MagicDNSSuffix
     ```

   - **OAuth クライアント作成**: Tailscale Admin Console → **Settings** → **OAuth clients**（または **Trust credentials**）からクライアントを発行し、`policy_file`（write、前提の `devices:core:read`・`devices:posture_attributes` を含む）および `users` スコープを付与します。なお Tailscale の OAuth クライアントでは `user-invites` API が非対応（404）のため、Tailnet 未参加の外部ユーザーが `/register` した場合は `#ml-admin` 通知に従い **Users → Invite external users** から手動招待してください（既に参加済みのメンバーは `GET /users` で自動判定されます）。

   - **Subnet Router の設定（VM 専用帯のみ広報）**: `ml-gate` ホスト上で IP フォワーディングを有効化し、貸し出し VM 専用帯（`192.168.201.0/24`、`192.168.202.0/24`、`192.168.203.0/24`）を Subnet Router として広報します（インフラ帯 `192.168.200.0/24` は一般利用者へ広報しません）。

     ```bash
     sudo tailscale up --advertise-routes=192.168.201.0/24,192.168.202.0/24,192.168.203.0/24
     ```

     実行後、Tailscale Admin Console → **Machines** → `ml-gate` → **Edit route settings** から上記 3 サブネットの広報を承認してください。

   - **Direct 接続の安定化（任意・DERP リレー回避）**: クライアント側が Docker ゲートウェイ（`compose.tailscale-proxy.yaml`）や Symmetric NAT 配下にある場合、サーバー側も NAT ポート未開放だと Tailscale が DERP リレー経由になり Sunshine 等の遅延・ドロップが増えます。上流ルーターで `ml-gate`（`192.168.200.2`）向けに UDP ポートを 1 つ静的 NAT 開放し、`/etc/default/tailscaled` の `PORT` を同じ番号に揃えて `sudo systemctl restart tailscaled` すると Direct 接続が安定します（MAP-E 環境の RTX1300 等では `show nat descriptor address <N>` で割り当てポート範囲を確認し、範囲内の `<PORT>` で `nat descriptor masquerade static <N> 1 192.168.200.2 udp <PORT>` を設定します。未設定または将来ポート範囲が変わった場合でも自動で DERP へフォールバックするため通信は途切れません）。

3. **`/etc/ml-gate/env` の編集（Discord 以外の項目を先行入力）**

   - `vim` で `/etc/ml-gate/env` を開き、`TS_OAUTH_CLIENT_ID`・`TS_OAUTH_CLIENT_SECRET`・`RESTIC_PASSWORD`・`PVE_ADMIN_PASSWORD`（Proxmox ノード受け入れ時の初回 API トークン発行に使用）を設定します。Discord が未設定の間は `DISCORD_TOKEN=pending-discord-setup` のまま進めて構いません（`mlgatectl` や以降のステージは動作します）。

   ```bash
   sudo vim /etc/ml-gate/env
   ```

______________________________________________________________________

## ステップ 2: `ml-smb` 展開・NAS バックアップ・監視の構成

1. **UGREEN NAS 上への `ml-smb` コンテナ展開（`192.168.200.3`）**

   - UGREEN DXP4800 Plus（`.200.11`）上で、標準 Debian Samba コンテナ [`provision/smb_container/compose.smb.yaml`](../provision/smb_container/compose.smb.yaml) を展開します（macvlan で `192.168.200.3` を割り当て、10GbE 直結・UGOS 本体の SMB と完全分離）。
   - Btrfs ボリューム上で `users`（`/srv/ml/users`）と `datasets`（`/srv/ml/datasets`）の **Btrfs 日次スナップショット** を有効化しておきます。
   - `/var/lib/samba/private`、`/etc/samba`、`/var/lib/ml-smb`（コンテナ再作成時のアカウント同期および SSH ホスト鍵永続化用）を永続ボリュームにマウントし、`ML_SMB_AUTHORIZED_KEYS` に `ml-gate` の制御用公開鍵（`sudo cat /etc/ml-gate/ssh/id_ed25519.pub`）を渡して起動します。コンテナ内の制御用 SSH デーモンは、UGOS Pro ホスト側の SSH 停止処理（`pkill`/`killall sshd`）による巻き込み終了を避けるため別名バイナリ（`/usr/local/sbin/ml-smb-ctl`）で監視・自動再起動されます。

   ```bash
   # UGREEN NAS 上で実行（MACVLAN_PARENT は 10GbE NIC 名に合わせる）
   cd provision/smb_container
   ML_SMB_AUTHORIZED_KEYS="$(cat /path/to/ml-gate-id_ed25519.pub)" \
   MACVLAN_PARENT=eth0 \
     docker compose -f compose.smb.yaml up -d --build
   ```

   - 同梱のサイドカー `ml-smb-updater` は 5 分周期で `main` を確認し、GitHub CI が全通過かつ `provision/smb_container/` に変更があるときだけ既存のボリューム・公開鍵・IP を維持したまま `ml-smb` を自動再ビルドします（更新後 `healthy` にならなければ旧イメージへ自動ロールバックします。無効化する場合は `ML_SMB_AUTO_UPDATE=false`、手動で即時適用する場合は `docker exec ml-smb-updater python3 /usr/local/bin/updater.py --once --force` を実行します）。

2. **UGREEN NAS のバックアップ用 NFS 設定と `/nas-admin` マウント（`just gate-nas`）**

   - UGREEN NAS 管理画面（**共有フォルダ** → `/volume1/public` → **NFS 権限**）で、`ml-gate`（`192.168.200.2`）に対して **読み書き / Squash: `no_root_squash`** を設定します（VM 側の `~/nas` と `~/datasets` 配信は `ml-smb` コンテナ経由で SMB3 認証するため、GPU ノードや VM から NAS 本体への NFS 権限は不要です）。

   - `ml-gate` 上で次を実行します。

     ```bash
     just gate-nas
     ```

   - `gate-nas`（`./install.sh nas`）は `showmount -e` 確認、`/etc/fstab` への `vers=3,hard,_netdev,nofail,x-systemd.automount` 追記、`remote-fs.target` 再起動、`/nas-admin/.root_squash_check` による `no_root_squash` 検証、`/nas-admin/backup/ml-gate`（`0700`）作成を冪等に実行します。

3. **遠隔 SFTP バックアップと `restic` 2 拠点リポジトリ初期化（`just gate-backup-init`）**

   - ステップ 1 で生成した公開鍵（`sudo cat /etc/ml-gate/ssh/backup_sftp_ed25519.pub`）を遠隔バックアップ先（`config/prod.toml` 既定: `geson@100.108.249.10`）の `~/.ssh/authorized_keys` に登録します（可能であれば `ForceCommand internal-sftp` 等で SFTP 専用に制限してください）。

   - 登録後、次を実行して SSH 疎通確認・ローカル（`/nas-admin/backup/ml-gate`）と遠隔 SFTP の `restic init`・初回バックアップ試験を行います。

     ```bash
     just gate-backup-init
     ```

   - `ml-gate` の 1 時間周期ジョブは SQLite スナップショット（`/var/lib/ml-gate/snapshot/registry.db`）と `/etc/ml-gate/` 配下の鍵・トークン状態ファイル（`pve-tokens.json`、`smb-users.json`）をローカル・遠隔の 2 拠点へ暗号化バックアップします。成功時刻は `paths.backup_textfile_path`（既定: `/var/lib/prometheus/node-exporter/mlgate_backup.prom`）に書き出され、`BackupStale` アラートで監視されます（`/etc/ml-gate/env` と `/etc/ml-gate/ssh/` 自体も必ず別途外部退避してください）。

4. **Prometheus / Node Exporter / Alertmanager の構成（`just gate-monitoring`）**

   - Raspberry Pi（`ml-gate`）が microSD 起動の場合は書き込み寿命を守るため、`PROMETHEUS_TSDB_PATH` に USB SSD または `tmpfs`（例: `/run/prometheus-tsdb`、保持期間 2 日）を指定して実行します。

     ```bash
     PROMETHEUS_TSDB_PATH=/run/prometheus-tsdb just gate-monitoring
     ```

   - `gate-monitoring`（`./install.sh monitoring`）は `/etc/prometheus/prometheus.yml`（`pve_node` と `ml_vm` の分離された `file_sd_configs`）・`/etc/prometheus/rules/mlgate.rules.yml`（`NodeDown` / `NodeStorageHigh` / `GpuTemperatureHigh` / `BackupStale`）・`/etc/prometheus/targets/pve_nodes.json`・`/etc/prometheus/targets/ml_vms.json`・`/etc/default/prometheus`（`--web.enable-lifecycle`）・`/etc/default/prometheus-node-exporter`・`/etc/prometheus/alertmanager.yml` を配置し、サービスを再起動します。

   - `DISCORD_ALERT_WEBHOOK_URL` がまだ空の場合、Alertmanager は `discord_configs` なしの有効な no-op レシーバ構成で起動するため、Discord 設定前でも監視スタックを先に立ち上げられます。

5. **疎通・健全性の一括確認（`just gate-check`）**

   ```bash
   just gate-check
   ```

   - `mlgatectl check-config`・`mlgatectl check-tailscale`・`/nas-admin` マウント・`mlgatectl backup --json` をまとめて検証し、Discord の設定状態（`pending-discord-setup` か有効化可能か）を表示します。

______________________________________________________________________

## ステップ 3: Proxmox VE ノードの無人導入と受け入れ・取り外し

1. **共通インストール USB の作成と物理ノードへの無人 OS 導入**

   - [`provision/pve_iso/build_iso.sh`](../provision/pve_iso/build_iso.sh)（または `just pve-iso`）で、`http://192.168.200.2:8880/pve-install` を参照する共通 Proxmox VE 自動インストール ISO を 1 本作成し、USB メモリまたは BMC Virtual Media に用意します。
   - 物理マシンの BIOS 設定・未知 MAC の `404`（`#ml-admin` 通知）から `machines.yaml` 追記・再起動（`200` `answer.toml` 応答・`install_locked = 1`）・`POST /pve-firstboot` 自動受け入れまでの詳細は [`docs/os-install.md`](os-install.md) を参照してください。

2. **`machines.yaml` への登録と同期（`just ctl node sync`）**

   - `#ml-admin` に投稿された MAC アドレス・ディスク一覧を確認し、[`machines.yaml`](../machines.yaml) の `nodes:` に `ip`・`mac`・`install_disk`・期待する `gpus`（必要に応じて `extra_pools` の `fast`/`hdd`、`allow_flavors`、`pci_devices`）を追記して commit & push します。
   - `ml-gate` 側へマシン定義を取り込みます（`just ctl` は `/etc/ml-gate/env` を読み込んで `/opt/ml-gate/.venv/bin/mlgatectl` を実行します）。

   ```bash
   vim machines.yaml
   just ctl node sync
   ```

3. **ノードの受け入れ（自動 `first-boot` または `just ctl node onboard`）**

   - 無人インストール後は `[first-boot]` フックが `POST /pve-firstboot` を呼び出し、自動で受け入れ処理（API トークン発行、`fast`/`hdd` プール構築、IOMMU/VFIO 構成、PCIe/IOMMU グループ検証、Proxmox Firewall と `node_exporter` 設定、Debian 13 テンプレート `9001`–`9012` 構築、スモークテスト）が走ります。
   - 既存の Proxmox VE ノードを手動で受け入れる場合、または途中失敗から再実行する場合は次を実行します（全ステップ冪等のため途中から再開できます）。

   ```bash
   just ctl node onboard <node-name>
   ```

4. **再インストールロックの解除（`just ctl node unlock-install`）**

   - USB の挿し忘れによる誤消去を防ぐため、初回 `200` 応答時点で `install_locked = 1` が設定され、以降の `POST /pve-install` は `403` で拒否されます。意図的に OS を入れ直す場合のみロックを解除してから再起動してください。

   ```bash
   just ctl node unlock-install <node-name>
   ```

5. **ノードの取り外し（`just ctl node retire`）**

   - `machines.yaml` から削除（または `retire: true` を設定）して `just ctl node sync` を実行するか、直接 `just ctl node retire <node-name>` を実行すると `state = 'retiring'` になり新規 `/request` と `/start` を停止します。残存 VM が 0 台になると自動的に監視対象から外れて `retired` になります。

   ```bash
   just ctl node retire <node-name>
   ```

6. **ベースイメージ（Debian 13 VM テンプレート）の定期リビルドと手動即時更新**

   - `config/prod.toml` の `[templates]`（既定: `auto_rebuild_enabled = true`、`rebuild_hour_utc = 19` = JST 04:00 台）および `/config` の `templates.rebuild_interval`（既定: `7d`、`global` / `node` スコープ、`0` で無効化可能）に従い、`ml-gate` が各 `active` ノードのベーステンプレートを 1 台ずつ順次リビルドします。
   - リビルド時は Debian 公式 `SHA512SUMS` で最新 Cloud Image を確認・更新し、`apt-get dist-upgrade` でセキュリティパッチを当てた新世代テンプレートを予約 VMID 帯（`9000`〜`9099`）の空き VMID に無停止構築します。切替後、既存 VM から参照されなくなった旧世代テンプレートは自動回収されます（既存 VM の停止は不要）。
   - 緊急のセキュリティパッチ適用などで次回スケジュールを待たずに即時リビルドする場合は次を実行します。

   ```bash
   just ctl node rebuild-templates <node-name>
   just ctl node rebuild-templates --all
   ```

______________________________________________________________________

## ステップ 4: Discord Bot・サーバー設定と `ml-gate.service` 有効化（最終ステップ）

1. **開発者モードの有効化（ID 取得の準備）**

   - Discord クライアント左下の歯車（**ユーザー設定**）→ **詳細設定** → **開発者モード** を **ON** にします。
   - 有効化すると、サーバーアイコン・ロール名・チャンネル名・メッセージを右クリックして **「ID をコピー」**（または「メッセージリンクをコピー」）できるようになります。取得した各 ID は後の `/etc/ml-gate/env` または `config/prod.toml` で使います。

2. **ロール作成**

   - 対象サーバー名をクリック → **サーバー設定** → **ロール** → **ロールを作成** から以下の 2 ロールを作成します。
     - `ml-user`: 一般利用者ロール
     - `ml-admin`: 管理者ロール
   - それぞれのロール名を右クリック → **ID をコピー** でロール ID（`MLGATE_DISCORD__ROLE_USER` / `MLGATE_DISCORD__ROLE_ADMIN`）を控えます（Alertmanager の `NodeDown` メンションにも `MLGATE_DISCORD__ROLE_ADMIN` が使われます）。

3. **チャンネル作成と閲覧・投稿権限マトリクス**

   - 以下の 6 つのテキストチャンネルを作成し、各チャンネルの **チャンネルの編集（歯車）** → **権限** で `@everyone`・`ml-user`・`ml-admin`・Bot（招待後に Bot ロールまたは Bot メンバーを追加）の権限を次の表どおり設定します。

   | チャンネル     | `@everyone` | `ml-user`         | `ml-admin`        | Bot                                                                            | 用途                                                                                                |
   | -------------- | ----------- | ----------------- | ----------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------- |
   | `#ml-readme`   | 閲覧不可    | 閲覧可 / 送信拒否 | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可 / メッセージ管理可 | 最小限の利用案内（`docs/discord-readme.md` を git 更新に追従して自動投稿・GitHub 詳細ガイドへ誘導） |
   | `#ml-status`   | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可 / メッセージ管理可 | 全ノード状態の常設ボード（UI 付き）・`/status` 等実行（通常投稿は自動削除）                         |
   | `#ml-activity` | 閲覧不可    | 閲覧可 / 送信拒否 | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可                                             | VM 作成・起動・予約・`shutdown`・破棄・メンテナンス切替の履歴                                       |
   | `#ml-general`  | 閲覧不可    | 閲覧可 / 送信可   | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | 通常の連絡・相談・雑談・利用案内ピン留め・コマンド実行                                              |
   | `#ml-admin`    | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信可   | 閲覧可 / 送信可 / 埋め込みリンク可 / メッセージ履歴を読む可                    | 利用者登録・無人導入（未知 MAC 含む）・管理者操作監査・削除予定・git 同期結果                       |
   | `#ml-alerts`   | 閲覧不可    | 閲覧不可          | 閲覧可 / 送信拒否 | 閲覧可 / 送信可 / 埋め込みリンク可（Alertmanager は Webhook）                  | `NodeDown`・`NodeStorageHigh`・`GpuTemperatureHigh`・`BackupStale` 通知                             |

   - **権限設定の要点**:
     - 全チャンネルで `@everyone` の **チャンネルを見る**（`View Channels`）を **✕（拒否）** にし、許可するロールのみ **✓（許可）** にします。
     - `#ml-readme` は読み取り専用の案内チャンネルとして `ml-user` / `ml-admin` の **メッセージを送信** を **✕（拒否）** にし、Bot に送信・履歴閲覧・メッセージ管理権限を付与します（`MLGATE_DISCORD__CHANNEL_README` を設定すると 5 分周期の git 同期で `docs/discord-readme.md` が自動投稿・更新されます）。
     - `#ml-status` では利用者が `/status` などのスラッシュコマンドを実行できるよう `ml-user` / `ml-admin` の **メッセージを送信**（`Send Messages`）を **✓（許可）** にし、Bot に **メッセージの管理**（`Manage Messages`）を付与します（人間の通常テキスト投稿は Bot が自動削除し、常設ボードを維持します）。
     - `#ml-activity` では `ml-user` / `ml-admin` の **メッセージを送信**（`Send Messages`）を **✕（拒否）** にし、Bot のみ **✓** にします。
     - `#ml-alerts` では `ml-admin` の **メッセージを送信** を **✕** にし、Bot のみ **✓** にします（Alertmanager からの通知は後述の Webhook 経由で投稿されます）。
   - 各チャンネルを右クリック → **ID をコピー** でチャンネル ID（`MLGATE_DISCORD__CHANNEL_*`）を控えます。サーバーアイコン右クリック → **ID をコピー** でギルド ID（`MLGATE_DISCORD__GUILD_ID`）も控えます。

4. **`#ml-alerts` の Webhook 作成**

   - `#ml-alerts` の **チャンネルの編集** → **連携サービス** → **ウェブフック** → **新しいウェブフック** をクリックします。
   - 名前（例: `ml-alerts-alertmanager`）を設定し、**ウェブフック URL をコピー** して `DISCORD_ALERT_WEBHOOK_URL` として控えます。`just gate-monitoring` 実行時、Alertmanager は `alertname="NodeDown"` のアラートを `discord-alerts-admin` レシーバへ振り分け、`MLGATE_DISCORD__ROLE_ADMIN` へのメンション付きで `#ml-alerts` へ投稿します。

5. **Discord Developer Portal でのアプリケーション & Bot 作成と招待**

   - [Discord Developer Portal](https://discord.com/developers/applications) を開き、**New Application** からアプリケーション（例: `ml-gate`）を作成します。
   - 左メニュー **Bot** を開き、**Reset Token** を押して表示された Bot トークンをコピーします（`DISCORD_TOKEN` として使用。再表示できないため安全な場所へ保管してください）。
   - 同じ **Bot** ページの **Privileged Gateway Intents** セクションで **Server Members Intent**（`intents.members = True`）を **ON** にして **Save Changes** を押します（`ml-admin` / `ml-user` ロール同期に必須）。
   - 左メニュー **OAuth2** → **URL Generator** を開きます:
     - **SCOPES**: `bot` と `applications.commands` にチェックを入れます。
     - **BOT PERMISSIONS**: `View Channels`（チャンネルを見る）、`Send Messages`（メッセージを送信）、`Manage Messages`（メッセージの管理、`#ml-status` の通常投稿自動削除用）、`Embed Links`（埋め込みリンク）、`Read Message History`（メッセージ履歴を読む、`#ml-status` の常設メッセージ更新用）にチェックを入れます。
   - 画面下部に生成された **GENERATED URL** をブラウザで開き、対象サーバーを選択して Bot を招待します。招待後、手順 3 の各チャンネル権限で Bot ロール／メンバーの許可を確認してください。

6. **スラッシュコマンドの実行制限**

   - 対象サーバーの **サーバー設定** → **連携サービス** → 招待した Bot 名 を開きます。
   - **コマンド** 一覧から管理者専用コマンド（`/delete`、`/restore`、`/config`、`/maintenance`）について、`@everyone` と `ml-user` を拒否し、`ml-admin` ロールのみ実行許可に設定します（Bot 側でも二重にロール検査を行います）。

7. **利用者向け案内（`#ml-readme` 自動同期と初回 DM リンク）**

   - `MLGATE_DISCORD__CHANNEL_README` に `#ml-readme` のチャンネル ID を設定すると、`ml-gate` が 5 分周期の git 同期で最小限の概要 [`docs/discord-readme.md`](discord-readme.md)（GitHub 上の [`docs/user-guide.md`](user-guide.md) へのリンク付き）を自動的に投稿・編集同期します（即時反映したい場合は `just ctl tick --kind 5m` を実行します）。
   - 必要に応じて [`specs/12_user_guide.md`](../specs/12_user_guide.md) の 1 画面サマリーも `#ml-general` にピン留めできます。
   - `#ml-readme` の先頭メッセージ（または `#ml-general` のピン留め投稿）を右クリック → **メッセージリンクをコピー** で URL（`https://discord.com/channels/<guild_id>/<channel_id>/<message_id>`）を取得し、`MLGATE_DOCS__USER_GUIDE_URL`（または `config/prod.toml` の `[docs] user_guide_url`）に設定すると、初回 `/request` 時の DM に案内リンクが自動で添えられます。

8. **Discord プロファイル（開発 `dev` / 本番 `prod`）の設定・サービス有効化・ワンコマンド切替**

   - `ml-gate` は共通設定 `/etc/ml-gate/env` の上に、アクティブな Discord プロファイル（`/etc/ml-gate/discord.env` シンボリックリンク → `discord.dev.env` または `discord.prod.env`）を重ねて読み込みます。これにより、同じ `ml-gate`・Proxmox ノード・`ml-smb`・SQLite DB を維持したまま、開発用 Discord サーバーと本番 Discord サーバーを 1 コマンドで行き来できます。
   - 開発用・本番用それぞれのファイル（`0600`）に Bot トークン・各 ID・Webhook URL を記入します（片方だけ先に記入してテストを始められます）。

   ```bash
   sudo vim /etc/ml-gate/discord.dev.env
   sudo vim /etc/ml-gate/discord.prod.env
   ```

   ```bash
   DISCORD_TOKEN=<bot-token>

   MLGATE_DISCORD__GUILD_ID=<guild-id>
   MLGATE_DISCORD__ROLE_USER=<ml-user-role-id>
   MLGATE_DISCORD__ROLE_ADMIN=<ml-admin-role-id>
   MLGATE_DISCORD__CHANNEL_STATUS=<ml-status-channel-id>
   MLGATE_DISCORD__CHANNEL_ACTIVITY=<ml-activity-channel-id>
   MLGATE_DISCORD__CHANNEL_GENERAL=<ml-general-channel-id>
   MLGATE_DISCORD__CHANNEL_README=<ml-readme-channel-id>
   MLGATE_DISCORD__CHANNEL_ADMIN=<ml-admin-channel-id>
   MLGATE_DISCORD__CHANNEL_ALERTS=<ml-alerts-channel-id>
   MLGATE_DOCS__USER_GUIDE_URL=<pinned-guide-message-url>

   DISCORD_ALERT_WEBHOOK_URL=<alerts-webhook-url>
   ```

   - 初回起動時は使用するプロファイル（例: `dev`）を選択し、Alertmanager 設定反映・全体確認のうえで `ml-gate.service` を有効化します。

   ```bash
   just gate-discord dev
   just gate-monitoring
   just gate-check
   just gate-enable
   ```

   - 稼働中に開発用 Discord と本番 Discord を切り替えるときは、次の 1 コマンドだけで完結します（トークン検証、`discord.env` リンク更新、切替先 `#ml-status` 即時再投稿のための `status_messages` キャッシュクリア、`alertmanager.yml` 再生成と `prometheus-alertmanager` 再起動、`ml-gate.service` 再起動を一括実行します）。

   ```bash
   just gate-discord prod    # 本番 Discord へ切替
   just gate-discord dev     # 開発 Discord へ切替
   just gate-discord status  # 現在の接続先プロファイルを確認
   ```

   （プロファイル機能を使わず `/etc/ml-gate/env` 1 ファイルに直接 `DISCORD_TOKEN` 等を書く単一ファイル構成もそのまま動作します。）

   `ml-gate.service` は Discord Bot と並行して、Proxmox 無人導入 HTTP サーバー（`:8880`）および 1 分・5 分・1 時間の定期ループを実行します。

______________________________________________________________________

## ステップ 5: Proxmox 上での E2E 検証

本番導入前や大きな仕様変更時は、隔離ネットワーク（`192.168.248.0/22`）上の使い捨て単体 Proxmox VE で結合試験（10 シナリオ: VM 作成・3 階層ホーム直下マウント・Proxmox Firewall 隔離・`~/datasets` 共有・`/shutdown`/`/start`・FIFO 予約キュー・`/extend` 競合・`/clone`・`allow_flavors`・`POST /pve-install` 200/403/404・`/destroy`/`/delete`/`/restore`）を通します。詳細は [`specs/07_test_environment.md`](../specs/07_test_environment.md) を参照してください。

```bash
# 初回のみ: Proxmox 自動インストールとベースイメージ作成
just pve-base

# 使い捨て Proxmox 起動 -> OpenTofu で t-gate / t-smb 作成 -> 受け入れ
just e2e-up

# ML_GATE_E2E=1 ML_GATE_ENV=test で結合試験 10 シナリオを実行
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

`specs/` 内の設計方針に対して採用した既定値です。本番導入前に運用方針と一致するか確認してください。

| 項目                            | 採用した既定値                                                                                 | 参照・根拠                                                            |
| ------------------------------- | ---------------------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| Proxmox ノード構成              | 単体 Proxmox VE 独立ノード群（Corosync クラスタなし）                                          | `specs/01_resources.md` §1, `specs/08_core_tools.md`                  |
| ゲスト VM ベース OS             | Debian 13 (Trixie) Generic Cloud Image（`default`/`desktop`）                                  | `specs/03_vm_templates.md` §1–2                                       |
| `expiring` DM 通知              | 有効、`notify.expiring_before = "1h"`（DM ブロック時は `#ml-general` に秘密情報なしで通知）    | `specs/02_user_management_spec.md` §10, `specs/05_discord_spec.md` §5 |
| Prometheus TSDB（Raspberry Pi） | `PROMETHEUS_TSDB_PATH` に USB SSD または `tmpfs`、保持 `2d`                                    | `specs/04_status_spec.md` §3.1, `install.sh`                          |
| `ml-gate` 起動方式              | `/etc/systemd/system/ml-gate.service`（`install.sh services` / `just gate-enable`）            | `mlgate_adapters.daemon:main`                                         |
| ベースイメージ定期リビルド      | 有効（`prod.toml`）、週 1 回（`templates.rebuild_interval = "7d"`）、JST 04:00 台（UTC 19 時） | `specs/03_vm_templates.md` §5, `config/prod.toml`                     |
