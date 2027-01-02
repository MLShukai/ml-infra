# ユーザー・VM ライフサイクル管理 仕様書（v2.2 叩き台）

最終更新: 2026-12-16
関連: `01_resources.md`（ネットワーク・ノード・3 階層ストレージ・Flavor）／ `03_vm_templates.md`（ゲスト VM テンプレート）／ `04_status_spec.md`（`/status` と監視）／ `05_discord_spec.md`（Discord 表示）

---

## 1. 目的と範囲

- **目的**: 社内メンバーと外部研究者（3〜4 人規模）が、Discord から必要な GPU リソース枠（Flavor）を選んで自分専用の VM を確保し、完全な `sudo` 権限のもとで自由に実験・保存（`shutdown`）・複製（`clone`）・破棄（`destroy`）できるようにする
- **範囲**: 利用者登録、SSH 公開鍵の管理、オンデマンド VM の作成・起動・停止・期限延長・複製・破棄、空き枠がないときの予約キュー、Tailscale ACL によるアクセス制御、ホーム直下への 3 階層ストレージ（`~/fast`・`~/hdd`）および Samba ゲートウェイ経由の共有データセット（`~/datasets`）・個人フォルダ（`~/nas`）のマウント、通知、利用者削除と復元、設定値管理、`ml-gate` のバックアップ
- **範囲外**: 物理ノードをまたぐ VM の移動（マイグレーション）、バッチジョブスケジューラ

## 2. 用語

| 用語 | 意味 |
|---|---|
| 利用者 | Discord ロール `ml-user` を持ち、`/register` を済ませた人 |
| 管理者 | Discord ロール `ml-admin` を持つ人 |
| ノード | 独立した単体 Proxmox VE が動く物理 GPU マシン（Corosync クラスタは組まない） |
| Flavor（枠） | `/request` で選べるリソースの組み合わせ（GPU 種別×枚数マップ・vCPU・RAM・システムディスク容量。例: `4090-2`、`radeon-set`） |
| VM | 利用者ごとに切り出された独立仮想マシン。作成から破棄まで不変の固定 IP（`192.168.201.1`〜`203.254`）と完全な `sudo` を持つ |
| `shutdown`（停止） | VM のゲスト OS をシャットダウンし、PCIe GPU を取り外して空きプールに戻す操作。システムディスク・追加ディスク（`~/fast`・`~/hdd`）・固定 IP はそのまま残る |
| `start`（起動） | 停止中の VM に同じ物理ノードの空き GPU を再び取り付けて起動する操作 |
| `clone`（複製） | 停止中の自分の VM のシステムディスク（`/`）を同じ物理ノード上で独立コピーし、新しい固定 IP（および空の `~/fast`・`~/hdd`）を持った別 VM を作る操作 |
| `destroy`（破棄） | VM とその全ローカル仮想ディスク（`/`・`~/fast`・`~/hdd`）を完全に消去し、固定 IP をプールへ返却する操作 |
| 予約 | 要求した Flavor の空き枠がないときに順番待ちキュー（`create_queued` / `start_queued`）に入ること |

## 3. 全体構成

| コンポーネント | 場所 | 役割 |
|---|---|---|
| `ml-gate` | `192.168.200.2`（Raspberry Pi） | Discord Bot、CLI（`mlgatectl`）、レジストリ（SQLite）、スケジューラ、Proxmox 無人導入 HTTP サーバー、Prometheus / Alertmanager、Tailscale Subnet Router を担う |
| `ml-smb` | `192.168.200.3`（UGREEN NAS 上の Docker コンテナ） | 標準 Debian ベースの Samba コンテナ（macvlan で 10GbE 直結）。NAS ボリュームを直マウントし、`ml-gate` が発行する利用者別 SMB アカウントで各貸し出し VM に `~/nas` と `~/datasets` を提供する |
| Proxmox VE API | 各物理ノード（`:8006`） | 単体ノードごとの VM クローン作成、追加ディスク（`fast` / `hdd`）作成、Cloud-Init 設定、PCI Resource Mapping（`/cluster/mapping/pci`）経由での PCIe GPU（`hostpci`）着脱、起動・停止・削除、QEMU Guest Agent 実行を担う |
| Tailscale API | クラウド | 利用者の Tailnet 招待と、稼働中 VM の IP に対する ACL の動的更新を行う |
| NAS | `192.168.200.11`（UGREEN） | `ml-smb` のバックエンドストレージ（Btrfs 定期スナップショット有効）および `ml-gate` のバックアップ保存先 |
| 遠隔の共有ディスク | 別拠点マシン（Tailscale 経由 SFTP） | `ml-gate` バックアップの 2 つ目の保存先 |

**設計原則**

1. **各物理ノードは単体 Proxmox VE として疎結合に保ち、`ml-gate` のレジストリを割り当て・予約の正本とする。** 使わないノードを電源断しても他ノードの運用に一切影響させない
2. **VM は作成された物理ノードに固定する。** 停止・再起動・複製はすべて同じノードのローカルストレージ上で完結させる
3. **空きがあれば自動承認、なければ予約キューに入れる。** 期限が来たら自動で `shutdown` して GPU だけを解放し、利用者のディスク環境は失わせない
4. **ログイン直後のホーム（`~/`）に全ストレージを直接マウントし、境界防御はすべてゲスト外で行う。** VM 内では `sudo NOPASSWD: ALL` を渡し、隔離は Tailscale ACL・Proxmox Firewall・`ml-smb` の利用者別 SMB 認証で担保する

## 4. 権限

### Discord ロール

| ロール | できること |
|---|---|
| `ml-user` | `/register` `/key` `/request` `/shutdown`（自分の VM）`/start` `/change`（自分の VM）`/restart`（自分の VM）`/extend` `/clone` `/rename`（自分の VM）`/destroy`（自分の VM）`/desktop`（自分の VM）`/status` |
| `ml-admin` | 上記すべて。加えて `/delete` `/restore` `/config` `/maintenance` `/reboot`、他人の VM の `/shutdown`・`/restart`・`/destroy` |
| ロールなし | Bot のコマンドを一切使えない。レジストリに登録が残っていれば管理者が `/delete` の対象にできる |

### ゲスト VM 内のアカウントと管理者の境界

| アカウント | 用途 | 権限 |
|---|---|---|
| `<username>`（利用者の登録名） | 研究・開発作業 | UID / GID はレジストリ採番の `users.uid`（§5.1）。`sudo NOPASSWD: ALL`、`docker` グループ所属。本人の登録済み SSH 公開鍵のみを配置する（パスワード SSH ログイン無効、OS 既定の `debian` アカウントは作成しない） |

- 管理者はインフラ網（`192.168.200.0/24`）と全 Proxmox ノードの管理操作、および他人の VM に対する `/shutdown`・`/destroy` 権限を持つが、利用者のゲスト VM 内に管理者の個人アカウントや SSH 鍵は注入しない（緊急保守は Proxmox コンソールまたは QEMU Guest Agent で行う）

## 5. データモデル（レジストリ SQLite）

```sql
CREATE TABLE users (
  id              INTEGER PRIMARY KEY,
  discord_id      TEXT NOT NULL,
  username        TEXT NOT NULL,
  uid             INTEGER NOT NULL UNIQUE,  -- ml-smb 上の POSIX UID (20000〜59999、再利用しない)
  ts_email        TEXT NOT NULL,            -- Tailnet メンバー招待と ACL の主体
  is_admin        INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL,
  delete_at       TEXT,                     -- 削除予定日時。NULL なら有効
  deleted         INTEGER NOT NULL DEFAULT 0,
  deleted_at      TEXT
);
CREATE UNIQUE INDEX users_live_name    ON users(username)   WHERE deleted = 0;
CREATE UNIQUE INDEX users_live_discord ON users(discord_id) WHERE deleted = 0;

CREATE TABLE ssh_keys (
  id           INTEGER PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES users(id),
  key          TEXT NOT NULL,               -- "<type> <base64>"
  comment      TEXT,
  fingerprint  TEXT NOT NULL,               -- SHA256:...
  added_at     TEXT NOT NULL,
  UNIQUE (user_id, fingerprint)
);

CREATE TABLE nodes (
  name          TEXT PRIMARY KEY,
  ip            TEXT NOT NULL,
  mac           TEXT,
  state         TEXT NOT NULL,              -- pending_install | installing | onboarding | active | retiring | retired
  install_locked INTEGER NOT NULL DEFAULT 0,-- 1 なら自動インストーラからの再 POST を拒否（2周目誤消去防止）
  maintenance   INTEGER NOT NULL DEFAULT 0,
  onboard_step  TEXT,
  inventory     TEXT,                       -- PCI GPU / IOMMU / CPU / RAM / ストレージプール情報（JSON）
  templates_rev TEXT
);

CREATE TABLE vms (
  id                    INTEGER PRIMARY KEY,
  name                  TEXT NOT NULL,      -- "<username>-<slug>"（例: alice-1, alice-llm）
  user_id               INTEGER NOT NULL REFERENCES users(id),
  node                  TEXT,               -- create_queued の間は NULL、作成時に確定し以後不変
  vmid                  INTEGER,            -- ノード内の Proxmox VMID（作成時に採番）
  ip                    TEXT NOT NULL,      -- 192.168.201.1〜203.254（作成予約〜destroyed 直前まで不変）
  flavor                TEXT NOT NULL,      -- 現在の Flavor 名（例: 4090-2, radeon-set）
  image                 TEXT NOT NULL,      -- default | desktop | raw
  state                 TEXT NOT NULL,      -- create_queued | running | stopped | start_queued | destroyed
  assigned_gpus         TEXT,               -- running 中に割り当てているノード内 GPU ID の JSON 配列（stopped 時は NULL）
  requested_duration_s  INTEGER NOT NULL,
  queued_at             TEXT,
  started_at            TEXT,
  expires_at            TEXT,
  expiring_notified     INTEGER NOT NULL DEFAULT 0,
  created_at            TEXT NOT NULL,
  destroyed_at          TEXT,
  needs_identity_regen  INTEGER NOT NULL DEFAULT 0,
  vcpus                 INTEGER,            -- カスタム vCPU 上書き（NULL なら Flavor 既定値）
  ram_gb                INTEGER,            -- カスタム RAM (GB) 上書き（NULL なら Flavor 既定値）
  requested_node        TEXT                -- /request の node 指定（NULL なら自動選択）
);
CREATE UNIQUE INDEX vms_live_name      ON vms(name)       WHERE state != 'destroyed';
CREATE UNIQUE INDEX vms_live_ip        ON vms(ip)         WHERE state != 'destroyed';
CREATE UNIQUE INDEX vms_live_node_vmid ON vms(node, vmid) WHERE state != 'destroyed' AND vmid IS NOT NULL;

CREATE TABLE settings (
  key         TEXT NOT NULL,
  scope       TEXT NOT NULL DEFAULT '*',    -- '*'（全体）| 'flavor:<name>' | 'node:<name>'
  value       TEXT NOT NULL,
  updated_by  INTEGER REFERENCES users(id),
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (key, scope)
);

CREATE TABLE events (
  id        INTEGER PRIMARY KEY,
  at        TEXT NOT NULL,
  kind      TEXT NOT NULL,
  user_id   INTEGER,
  vm_id     INTEGER,
  node      TEXT,
  payload   TEXT
);
```

- 単体 Proxmox ノード構成のため、`vmid` の一意制約は `(node, vmid)` ごとに持つ。各ノード内で VMID `9000`〜`9099` はシステム管理テンプレート用に予約し、貸し出し VM には `100`〜`8999` を採番する

### 5.1 ユーザー ID（UID / GID）と識別子の割り当て規則

- **UID / GID の統一と非再利用**:
  - `/register` 時に **`20000` から `59999` までの連番で `uid` を採番し、個人グループの GID も同じ番号とする**
  - この `uid` は **① `ml-smb` コンテナ内の POSIX ユーザー（＝UGREEN NAS 実ファイル上の所有者 UID）** と **② その利用者が作るすべてのゲスト VM 内の `<username>` アカウントの UID / GID** の両方で共通して使う（Debian 既定の UID `1000` 等との衝突も防ぐ）
  - **削除完了（`deleted = 1`）後も `uid` は絶対に再利用しない**。削除された利用者が過去に共有領域 `~/datasets` に残したデータセットのファイル所有権（削除権限）が、後から登録された別人に誤って引き継がれるのを防ぐためである（同じ `username` で再登録した場合は新しい `uid` が振られる）
- **ユーザー名**: `^[a-z][a-z0-9_-]{0,31}$`（1〜32 文字、Linux `useradd` / `utmp` 上限に準拠。`root` `ubuntu` `debian` `admin` `gop` `mlgate` `nobody` 等のシステム予約語は不可。削除予定の間はその名前を再取得できない）
- **VM 名**: 利用者が `name` に `my-exp` や `g_s_n`、`My_Exp` を指定した場合、入力とプレフィックス双方の大文字を小文字化・`_` を `-` に正規化したうえで正式名を `<dns-username>-<slug>`（Proxmox VE / RFC 1123 単一 DNS ラベル上限に準拠した `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`、最大 63 文字）とする（ゲスト OS・SMB のユーザー名は元の `<username>` のまま維持する）。正規化後に `<dns-username>-` で始まっていればプレフィックスを重複付与せず、省略時は `<dns-username>-1`、`<dns-username>-2` のようにクラスタ全体で未使用の最小連番を振る
- **SSH 公開鍵**: `ssh-ed25519`、`ecdsa-sha2-nistp256/384/521`、`sk-ssh-ed25519@openssh.com`、`sk-ecdsa-sha2-nistp256@openssh.com`、`ssh-rsa`（2048 ビット以上）。オプション付き鍵は拒否し、`ssh-keygen -l -f -` で検証する（上限 `keys.max_per_user`、既定 10 本）

## 6. コマンド仕様

コマンドの返信はすべて本人にだけ見える（ephemeral）。非同期の通知は DM で送る（`05_discord_spec.md`）。

- **Tailscale 招待完了前ガード**: `/register` 完了後、登録済みメールアドレスが ML 専用 Tailnet の有効メンバー（`status` が `active` または `idle`）として確認されるまでは、**`/register` 以外のコマンド・UI 操作（`/key`・`/request`・`/shutdown`・`/start`・`/restart`・`/extend`・`/clone`・`/rename`・`/destroy`・`/desktop`・`/status` および `#status` のボタン／セレクト操作）を実行不可**とする。実行を試みた場合は本人に Tailscale 招待の完了（およびメールアドレス修正用の `/register`）を案内するエラーを返し、同時に `#alerts` へ通知する。Tailnet への参加確認が取れ次第自動で解除され、`bot_state` に確認済みメールアドレスを記録する（`/register` でメールアドレスを変更した場合は再確認する）

### `/register`

- **入力**（モーダル）: ユーザー名（`^[a-z][a-z0-9_-]{0,31}$`）、SSH 公開鍵（1 本以上）、Tailscale アカウント（通常のメールアドレス、または GitHub／Passkey 連携時の `<user>@github`・`<user>@passkey`）
- **初回**:
  1. 入力を検証し、一意な `uid`（20000〜59999）を採番して `users` と `ssh_keys` に登録する
  2. `ml-smb` 上に同じ `uid:uid` の Linux/Samba ユーザー（ランダム生成 SMB シークレット）と個人フォルダ `/srv/ml/users/<username>`（`0700`）を自動作成する（§9）
  3. ML 専用 Tailnet に未参加のアカウントであればメンバー招待を送る（`@github`・`@passkey` 等の非メール形式や OAuth 非対応時は手動招待フォールバックとして `#admin` へ通知する）
- **2 回目以降**: Tailscale アカウントの更新のみ行う

### `/key add` ／ `/key remove <鍵>` ／ `/key list`

- 公開鍵の追加・削除（最後の 1 本は削除不可）・一覧表示を行う
- 変更時は、その利用者の `running` 中の全 VM に QEMU Guest Agent 経由で `~/.ssh/authorized_keys` を即時反映し、`stopped` 中の VM は Cloud-Init 設定を更新する

### `/request <flavor> [duration] [image] [name] [vcpus] [ram_gb] [node]`

- **引数**:
  - `flavor`: `machines.yaml` に定義された Flavor 名（例: `4060-1`, `4060-2`, `radeon-set`, `5070ti-1`, `3070-8`, CPU のみの `cpu-4` / `cpu-8` / `cpu-16`）
  - `duration`: `^\d+[mhdw]$`（大文字小文字不区別）。省略時は `request.default_duration`（既定 `1d`、範囲 `1h`〜`14d`）
  - `image`: `default`（既定）| `desktop`（内容は `03_vm_templates.md`。GPU なしの CPU-only Flavor は `default` のみ）
  - `name`: 任意の識別名（省略時は `<username>-<連番>`）
  - `vcpus` / `ram_gb`: 任意のカスタム vCPU 数・RAM 容量（GB）。物理ノード上限および `/config` の `vm.max_vcpus` / `vm.max_ram_gb` の範囲内で Flavor 既定値を上書きできる（省略時は Flavor 既定値）
  - `node`: 任意の配置先ノード名（省略時は Best-Fit で空きノードを自動選択）。指定時は対象ノードの稼働状態（`active`・非メンテナンス）・収容可否（`allow_flavors`・GPU・物理 CPU/RAM）・`node:<name>` スコープ設定を検証し、空きがなければそのノード限定の予約キュー（`create_queued`、`requested_node` 固定）へ入れる
- **上限チェック**: 未破棄 VM 数が `vm.max_per_user`（既定 5 台）に達している場合はエラーを返す
- **動作**:
  1. 固定 IP プール（`192.168.201.1`〜`203.254`）から未使用の IP を 1 つ確保する
  2. 指定された `flavor` を許可（`allow_flavors` 未設定または一致）し、必要な空き GPU・vCPU・RAM を持つ稼働可能ノードを探す（`node` 指定時は当該ノードのみを候補とする、§7）
  3. **空きノードがある場合（自動承認・即時起動）**:
     - ノードを確定し、対応テンプレートから `local-zfs` 上にシステムディスク（`/`）を Linked Clone する
     - そのノードに `extra_pools.fast` や `extra_pools.hdd` が定義されていれば、指定クォータの Thin 仮想ディスク（`scsi1`、`scsi2`）を自動作成してアタッチする
     - Cloud-Init（ユーザー、SSH 鍵、固定 IP `/22`、ホーム直下の `~/fast`・`~/hdd`・`~/nas`・`~/datasets` マウント）と Proxmox Firewall（同一利用者の他 `running` VM との双方向許可を含む）を設定し、空き GPU（`hostpci`）をアタッチして起動する
     - Tailscale ACL を更新して `ts_email → <ip>:*` を開放し、同一利用者の既存 `running` VM の Proxmox Firewall にも新 VM の固定 IP を同期した上で接続情報を返す（`desktop` の場合は初回パスワードも DM で送る）
  4. **空きノードがない場合（予約キュー）**:
     - `state = 'create_queued'` として登録し、待ち順番と固定 IP を返信する。枠が空き次第、自動作成・起動して DM で通知する

### `/shutdown <vm>`

- `running` 中の自分の VM をシャットダウンし、GPU を解放して `stopped` にする（管理者は他人の VM も可）
  1. Tailscale ACL からその VM の IP を外し、同一利用者の残存 `running` VM の Proxmox Firewall からもその IP を除去する
  2. Proxmox API で ACPI シャットダウンを送り、完了を待つ（`shutdown.timeout` 既定 120 秒超過時は強制 stop）
  3. VM 設定から PCIe GPU（`hostpci`）をすべて取り外し、`state = 'stopped'` に更新する（システムディスク・`~/fast`・`~/hdd`・固定 IP はそのまま温存される）
  4. 解放されたリソースで予約キューの引き当て処理を走らせる
- `start_queued` の VM に実行した場合は起動予約のみ取り消して `stopped` に戻す

### `/start <vm> [duration] [flavor] [vcpus] [ram_gb]`

- `stopped` 状態の自分の VM を再び起動する
  - `flavor` を指定する場合は、その VM が置かれている物理ノードで許可されており（`allow_flavors`）、かつそのノードの搭載リソースで賄える Flavor（CPU-only Flavor を含む）に変更して起動できる（例: `pve-3070` 上で `3070-8` ⇄ `3070-4` ⇄ `cpu-8` を切り替える）。`vcpus` / `ram_gb` も任意でカスタマイズできる（`flavor` を指定して `vcpus` / `ram_gb` を省略すると新 Flavor の既定値へリセット、`flavor` を省略すると前回値をベースに指定項目のみ更新）。**変更されるのは計算リソース（GPU 枚数・vCPU・RAM）と `vms.flavor` / `vcpus` / `ram_gb` のみとし、作成済みのシステムディスク容量（`scsi0`）は縮小・変更しない**
- その物理ノードに要求分の空きがあれば Proxmox Firewall を最新の同一利用者ピア構成へ更新してから GPU（必要な場合）をアタッチして起動し、Tailscale ACL 開放および同一利用者の既存 `running` VM の Firewall 同期を行う。空きがなければ `start_queued` に入って順番を待つ

### `/change <vm> [flavor] [vcpus] [ram_gb]`

- 未破棄（`stopped`・`running`・`create_queued`・`start_queued`）の自分の VM の Flavor やカスタム `vcpus` / `ram_gb` を変更する（CLI は `mlgatectl change <vm> [--flavor FLAVOR] [--vcpus N] [--ram-gb N]`）
- 少なくとも 1 項目以上の指定が必要（現在と同一内容への変更、および `desktop` VM の GPU なし Flavor 変更は拒否）。`flavor` 指定時に `vcpus` / `ram_gb` を省略すると新 Flavor の既定値にリセットされる
- **状態別の挙動**:
  - `stopped`: 同一ノードの許可・ハードウェア上限・`/config` 上限を検証したうえでレジストリを更新し、次回 `/start` 時に反映する
  - `create_queued` / `start_queued`: 上限・収容可否を検証してレジストリを更新し（`requested_node` 指定のある `create_queued` は指定ノードの上限・収容可否で検証）、空き枠で起動可能になった場合は即座に予約引き当てを実行する
  - `running`: 停止前にノード稼働状態・上限・空きリソース・予約競合（リソース増加時のみ）を検証し、空き不足や競合があれば稼働中 VM を止めずに拒否する。検証通過時は固定 IP と利用期限（`expires_at`）を保持したまま Proxmox 側でコールド再起動して反映し、余剰リソースが解放された場合は即座に予約キューを引き当てる（再起動失敗時は `stopped` へロールバックして Tailscale ACL・監視ターゲット・同一利用者の Firewall を同期する）

### `/restart <vm>`

- `running` 中の自分の VM を、現在のノード・Flavor・割り当て GPU・固定 IP・利用期限（`expires_at`）を保持したまま Proxmox 側から原子的にコールド再起動する（管理者は他人の VM も可。代理実行時は `#admin` に監査ログを残す）
  1. 権限・VM 状態（`running`）・ノード稼働状態（`active` かつ非メンテナンス）・GPU 割り当てを停止前に検証する
  2. Proxmox API でシャットダウン（タイムアウト時強制 stop）→ 同一 GPU を再アタッチして起動（最新の Proxmox 側 VM 設定・`cpu: host` 等も反映）→ QGA ゲスト再構成（`desktop` 時も既存の RDP/Sunshine パスワードを変更せず維持する）を行う
  3. 予約待ちキューへ GPU 枠を解放せず再起動するため、再起動中に他ユーザーへ枠を奪われない。万一停止後の起動・ゲスト構成に失敗した場合は、VM を `stopped`（GPU 解放）へロールバックして Tailscale ACL と監視ターゲットを同期する

### `/extend <vm> <duration>`

- `running` 中の自分の VM の期限を延長する（延長後の残り時間が `request.max_duration` 以下であり、かつ競合する予約待ちが 0 件のときのみ許可）

### `/clone <source_vm> [new_name]`

- **停止中（`stopped`）** の自分の VM を同じ物理ノード上で複製し、新しい固定 IP を持つ `stopped` 状態の VM を作る
- **動作**:
  1. 新しい固定 IP を 1 つ採番する
  2. 同じノードの `local-zfs` 上で **システムディスク（`/`、`scsi0`）のみを独立クローン（Full Clone）** する
  3. そのノードに `extra_pools.fast` / `hdd` がある場合は、**新しく空の Thin 仮想ディスク** を作成してアタッチする（元 VM の巨大な実験データはコピーしないため、十数秒で完了しコピー元を後から `/destroy` しても壊れない）
  4. Cloud-Init（新 IP・新ホスト名・`machine-id` と SSH ホスト鍵の再生成）を設定し、`state = 'stopped'` で登録する

### `/rename <vm> <new_name>`

- 未破棄（`create_queued`・`running`・`stopped`・`start_queued`）の自分の VM の名称を変更する（固定 IP・ディスク・割り当て GPU は不変）
- `new_name` は `/request`・`/clone` と同じく `<username>-<slug>` 形式へ正規化し、同一名や他の未破棄 VM との重複は拒否する
- 配置済み VM（`running`・`stopped`・`start_queued`）は Proxmox API（`PUT /nodes/{node}/qemu/{vmid}/config` の `name`）を更新した上でレジストリを更新し、`running` 中は Prometheus の `ml_vm` ターゲットも同期する

### `/destroy <vm>`

- 確認ボタン（60 秒有効）の後に、VM とその全ローカル仮想ディスク（`/`・`~/fast`・`~/hdd`）を Proxmox から完全削除し、固定 IP をプールへ返却する（`~/nas` と `~/datasets` のデータは消えない）

### `/desktop <vm>` ／ `/status` ／ 管理コマンド

- `/desktop <vm>`: `image = desktop` で `running` の VM の接続情報再表示・パスワード再発行（`11_remote_desktop.md`）
- `/status [mine | <node>]`: 空き状況・自分の VM 一覧・ノード詳細（`04_status_spec.md`）
- 管理コマンド（`ml-admin`）:
  - **`/delete <user> [日数]`**: 確認ボタン後、`delete_at`（既定 30 日後）を設定し、その利用者の全 `running` VM を即座に `shutdown`、全予約（`create_queued` / `start_queued`）を取り消し、Tailscale ACL から即時除外するとともに `ml-smb` の SMB アカウントを無効化（ロック）する。`delete_at` 経過後に定期処理が全未破棄 VM を `destroy` し、`ml-smb` アカウントと個人領域 `/srv/ml/users/<username>`、`ssh_keys` を削除して `deleted = 1` にする（`~/datasets` に置かれた共有データは削除しない）
  - **`/restore <user>`**: 削除予定（`deleted = 0`）の利用者の `delete_at` を NULL に戻し、`ml-smb` アカウントを再有効化する（`stopped` で残っていた VM は `/start` で再開可能）
  - **`/maintenance <node> on|off`**: ノードの新規割り当て・`/start` 受付の停止／再開
  - **`/reboot <node>`**: 確認ボタン（60 秒有効）の後に、`active` または `retiring` 状態の物理 Proxmox VE ノードへ Proxmox API（`POST /nodes/{node}/status` `command=reboot`）で再起動を要求する（CLI は `mlgatectl node reboot <node> [-y|--yes]`）。レジストリ上の `running` VM 状態（GPU 割り当て・固定 IP・`expires_at`）は維持し、稼働中 VM の所有者へ DM、`#activity`・`#admin` へ通知して監査イベント `node_reboot_requested` を記録する。ノード復旧後、稼働中だった VM は 1 分周期の定期処理で自動再起動される（メンテナンス中は解除後）
  - **`/config list|set|reset`**: §10 の設定値管理

## 7. スケジューリングと期限切れ

- **Best-Fit ノード選択**: 条件を満たす複数ノード（`state = 'active'` かつ `maintenance = 0`、ホスト OS 用予約 RAM 4 GB と `/config` の `vm.max_vcpus` / `vm.max_ram_gb` を満たす空きあり）がある場合、要求 GPU 種の残り空き枚数 → ノード全体の残り空き GPU 枚数 → 残り空き vCPU → 残り空き RAM が最も少ないノードから優先配置する（これにより GPU なし VM はすでに GPU が使われていて CPU・RAM だけ余っているノードを優先し、空き GPU ノードを温存する）
- **予約キューの引き当て（飢餓防止付き厳密 FIFO）**:
  - `create_queued`（ノード未確定、または `requested_node` 指定で特定ノード限定）と `start_queued`（ノード固定）を `queued_at` 昇順の単一リストで走査する
  - 先頭から順に起動可能な空きノードがあれば引き当て、起動できない予約に出会った場合は **その予約の候補ノード（`start_queued` は当該ノード、`requested_node` 付き `create_queued` は指定ノードが収容可能な場合のみ当該ノード、無指定 `create_queued` は収容可能かつノード上限を満たす全稼働ノード）における要求 `gpu_type`（GPU なし予約、または空き GPU はあるが CPU/RAM 不足で待機中の予約の場合はノードの計算リソース `*`）を予約ブロック中としてマーク** し、後続の小型リクエストが大型枠を追い越して飢餓状態にしないようにする（ブロック対象外の別ノード・別 GPU 種のリクエストは独立して起動する。ノード取り外し `retire_node` 時はそのノードを `requested_node` とする `create_queued` 予約を自動取消して IP を解放し、所有者へ DM 通知する）
  - `/extend` の競合判定も同じ基準を用い、自分の VM が稼働しているノードの GPU 種または計算リソースを予約ブロックしている待機リクエストが 1 件でもあれば延長を拒否する
- **1 分ごとの定期処理**:
  1. 期限 `notify.expiring_before`（既定 `1h`）前の DM 通知
  2. 期限（`expires_at`）到来時の **自動 `shutdown`** と予約引き当て（ノード電源断中に期限切れとなった VM も再起動せず停止・解放する）
  3. 稼働中（`running`）VM の Proxmox 側実状態チェック：
     - **物理ノード電源断・再起動後の自動再起動**: `stopped` を検知したノードの `uptime`（`GET /nodes/{node}/status`）からノード起動時刻を算出し、その VM の直近起動・再起動時刻より後にノードが再起動していると判定できた場合は、GPU 割り当て・固定 IP・利用期限（`expires_at`）を保持したまま `start_vm` → `configure_guest` →（`desktop` 時はパスワードを維持した）`setup_desktop` で自動的に再起動し、所有者 DM と `#activity` に通知する（メンテナンス中ノードでは保留し、解除後に自動再起動する。一時的な復旧失敗時は `running` を維持して次回再試行し、`#alerts` に重複排除付きで警告する）
     - **ゲスト内 `sudo poweroff` 同期**: ノード再起動を伴わない停止であれば、従来どおり GPU を解放して `stopped` に同期し、Tailscale ACL 更新・所有者 DM・`#activity` 通知・予約引き当てを行う
  - ※ `stopped` 状態の VM は個人のカスタムベース環境（`/clone` 元）として長期保持する使い方を前提とするため、**経過日数による自動削除は行わない**（容量は 1 人あたり保持上限 `vm.max_per_user` と物理ノードの `NodeStorageHigh` アラートで管理する）

## 8. Tailscale ACL 連携

- 管理者は `192.168.200.0/22:*` 全体にアクセス可とし、有効な一般利用者（`delete_at IS NULL` かつ `deleted = 0`）は自分が所有する `state = 'running'` の VM の IP 一覧（`<ip>:*`）にのみ通信を許可する
- `/register` 以外のユーザーコマンド実行前には `GET /api/v2/tailnet/{tailnet}/users` により登録メールアドレスの Tailnet 参加完了（`status` が `active` または `idle`）を確認し、未参加のまま VM 作成・ACL 同期等へ進むのを防ぐ（API 障害時は未参加と誤認せずエラーとして安全側で中断する）

## 9. ホーム直下のストレージ構成と `ml-smb`（NAS 連携）

利用者が SSH ログインしてすぐ `ls` で全ストレージを把握でき、`find ~/fast` 等でシンボリックリンクの罠を踏まないよう、**すべての追加ストレージはホーム直下（`/home/<username>/...`）に直接マウント** する。

| マウント先 | 実体の場所 | 寿命と保護の仕組み |
|---|---|---|
| `~`（`/`） | ノードの `local-zfs`（1TB システム SSD 等） | VM のシステム環境。`/shutdown` で保持、`/clone` で複製、`/destroy` で消去 |
| **`~/fast`** | ノードの `fast` ZFS プール（2TB 高速 SSD 等があるノードのみ） | VM 専用の高速データディスク（ext4、所有者 `<uid>:<uid>`）。`/shutdown` で保持、`/destroy` で消去、`/clone` 時は空で新規付与 |
| **`~/hdd`** | ノードの `hdd` LVM-thin プール（10TB HDD 等があるノードのみ） | VM 専用の大容量データディスク（ext4、所有者 `<uid>:<uid>`）。同上 |
| **`~/nas`** | `ml-smb`（`192.168.200.3`）の `[nas]` 共有（実体 `/srv/ml/users/%U`） | **本人専用（`0700`）の永続領域**。VM を `/destroy` しても残り、複数 VM 同時起動でも共有可能 |
| **`~/datasets`** | `ml-smb`（`192.168.200.3`）の `[datasets]` 共有（実体 `/srv/ml/datasets`） | **全員共有のデータセット領域**。サーバー側の Sticky Bit（`1777`）＋ `force create mode = 0644` / `force directory mode = 0755` ＋ 利用者別 SMB 認証により、**全員が閲覧・新規追加でき、変更・削除は「作成した本人（同一 `uid`）」と「管理者」のみ可能**（UGREEN NAS 側の Btrfs 日次スナップショットで本人の誤削除にも備える） |

- **Docker コンテナからの書き込み**: CIFS マウントは `/root/.nas-credentials`（利用者本人の SMB 認証情報）と `uid=<uid>,gid=<uid>` で張られるため、旧 NFSv3 `root_squash` 方式と異なり、**VM 内で `root` として動く通常の Docker コンテナ（`--user` 指定なし）からも `~/nas` や `~/datasets` にそのまま書き込め、`ml-smb` 側では自動的にその利用者の `uid` 所有として記録される**
- **マウントのセットアップ**: ネットワークと初期公開鍵は標準 Cloud-Init パラメータで設定し、VM 起動直後（Tailscale ACL 開放前）に QEMU Guest Agent 経由でテンプレート内の冪等セットアップスクリプトを実行して UID 整合・未フォーマット追加ディスクの `mkfs.ext4`・`/root/.nas-credentials`（`0600`）配置・`/etc/fstab` 登録とマウントを完了させる

## 10. 設定値（`/config`）とバックアップ方針

- 設定キー: `request.default_duration`（`1d`）、`request.min_duration`（`1h`）、`request.max_duration`（`14d`）、`vm.max_per_user`（`5`）、`vm.max_vcpus`（`0` = ノード上限、`global|flavor|node`）、`vm.max_ram_gb`（`0` = ノード上限、`global|flavor|node`）、`notify.expiring_before`（`1h`）、`shutdown.timeout`（`120s`）、`delete.grace_days`（`30`）、`keys.max_per_user`（`10`）、`templates.rebuild_interval`（`7d`）
- **バックアップの 3 区分**:
  1. **`ml-gate` 本体（Raspberry Pi）**: `registry.db`（SQLite `.backup`）と `/etc/ml-gate/`（設定・API トークン・SSH 鍵・`ml-smb` ユーザー台帳）を **restic** で 1 時間ごとに **① UGREEN NAS** と **② 別拠点マシン（Tailscale SFTP）** の 2 か所へ暗号化保存する
  2. **`~/nas` と `~/datasets`（UGREEN NAS 実データ）**: UGREEN NAS 側の **Btrfs 日次自動スナップショット** で誤削除に備え、再取得困難な個人領域（`users/`＝`~/nas`）は `datasets/` とディレクトリを分けて外部退避対象にしやすくする
  3. **各 VM のローカル領域（`~`・`~/fast`・`~/hdd`）**: スクラッチ領域として扱い自動バックアップ対象外とする（重要なコードは Git、成果物は `~/nas` に置く）
