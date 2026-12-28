# 利用者ガイド (`ml-infra`)

Discord から自分専用の GPU VM を確保し、SSH・VSCode・リモートデスクトップで開発するためのガイドです。

> *初めての方は「1. 初回準備と登録」から順に進めてください。コマンド一覧は [末尾](#%E3%82%B3%E3%83%9E%E3%83%B3%E3%83%89%E6%97%A9%E8%A6%8B%E8%A1%A8) にあります。*
> *`#readme` 用の最小案内は [`docs/discord-readme.md`](discord-readme.md)、`#general` ピン留め用サマリーは [`specs/12_user_guide.md`](../specs/12_user_guide.md) を参照してください。*

## 目次

- [1. 初回準備と登録](#1-%E5%88%9D%E5%9B%9E%E6%BA%96%E5%82%99%E3%81%A8%E7%99%BB%E9%8C%B2)
- [2. GPU VM の作成と接続](#2-gpu-vm-%E3%81%AE%E4%BD%9C%E6%88%90%E3%81%A8%E6%8E%A5%E7%B6%9A)
- [3. フォルダ構成とデータの寿命](#3-%E3%83%95%E3%82%A9%E3%83%AB%E3%83%80%E6%A7%8B%E6%88%90%E3%81%A8%E3%83%87%E3%83%BC%E3%82%BF%E3%81%AE%E5%AF%BF%E5%91%BD)
- [4. 日常の VM 管理](#4-%E6%97%A5%E5%B8%B8%E3%81%AE-vm-%E7%AE%A1%E7%90%86)
- [5. Docker + WireGuard 経由で接続する](#5-docker--wireguard-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B)
- [6. チャンネル使い分け・トラブル対応・コマンド早見表](#6-%E3%83%81%E3%83%A3%E3%83%B3%E3%83%8D%E3%83%AB%E4%BD%BF%E3%81%84%E5%88%86%E3%81%91%E3%83%88%E3%83%A9%E3%83%96%E3%83%AB%E5%AF%BE%E5%BF%9C%E3%82%B3%E3%83%9E%E3%83%B3%E3%83%89%E6%97%A9%E8%A6%8B%E8%A1%A8)

```mermaid
flowchart LR
    A["1. 準備と /register"] --> B["2. ML Infra Tailnet 切替"]
    B --> C["3. /request で VM 作成"]
    C --> D["4. SSH / VSCode / RDP"]
    D --> E["5. /shutdown で GPU 返却"]
    E --> F["/start 再開・/clone 複製"]
    E --> G["/destroy で破棄 (~/nas は残る)"]
```

______________________________________________________________________

## 1. 初回準備と登録

*ここまでの手順は最初の一度だけ行います（事前に管理者から `ml-user` ロールが付与されている必要があります）。*

1. **手元で 3 点を準備する**
   - **SSH 公開鍵**: 既存の `ed25519` 等の公開鍵（`.pub`）を用意します。
   - **Tailscale アカウント**: [Tailscale](https://tailscale.com/download) を導入し、Tailscale 上のログイン名（通常は**メールアドレス**、GitHub 連携なら **`<GitHubユーザー名>@github`**、Passkey なら **`<ユーザー名>@passkey`**）を確認します。
   - **Discord DM 受信**: 予約起動や期限通知、`desktop` パスワードは DM で届くため、対象サーバーを右クリック → **プライバシー設定** → **ダイレクトメッセージ** を **ON** にします。

<details>
<summary>SSH 鍵の作成コマンドと対応している鍵形式</summary>

```bash
# macOS / Linux / Windows PowerShell 共通
ssh-keygen -t ed25519 -C "your-name@laptop"

# 公開鍵の確認（macOS / Linux）
cat ~/.ssh/id_ed25519.pub
# 公開鍵の確認（Windows PowerShell）
Get-Content $HOME\.ssh\id_ed25519.pub
```

- 秘密鍵（`id_ed25519`）は絶対に共有しないでください。
- 対応形式: `ssh-ed25519`、`ecdsa-sha2-nistp256/384/521`、`sk-ssh-ed25519@openssh.com`、`sk-ecdsa-sha2-nistp256@openssh.com`、`ssh-rsa`

</details>

2. **`/register` で登録する**

   `#general` または `#status` で **`/register`** を実行し、モーダルに以下を入力します。

   - **ユーザー名**: *英小文字で始まり、英小文字・数字・`_`・`-` の 1〜32 文字（例: `alice`／登録後の変更不可）*
   - **SSH 公開鍵**: *1 行に 1 本、複数行で最大 10 本まで一括登録可*
   - **Tailscale アカウント（メール / `@github` 等）**: *Tailscale ログイン名（例: `alice@example.com`、GitHub 連携なら `username@github`、Passkey なら `username@passkey`）*

   登録が完了すると専用の永続領域（`~/nas`）が作成され、テスト用 DM が届きます。

   > *コマンドの返信はすべて **本人にしか見えない ephemeral メッセージ** です。Tailscale アカウントを後から変更したい場合は、再度 **`/register`** を実行して上書きしてください。*

3. **`ML Infra` Tailnet へ参加・切替する**

   まだ未参加の場合は、管理者から届く Tailscale の招待を承認してください。VM へ接続するときは、次のいずれかの方法で **`ML Infra`** Tailnet に繋ぎます。

   - **方法 A（通常）**: Tailscale アプリのログイン画面またはメニューの **Switch（アカウント切替）** から **`ML Infra`** を選択します（CLI は `tailscale switch --list` → `tailscale switch <対象>`）。
   - **方法 B（ホストの Tailnet を切り替えたくない場合）**: [5. Docker + WireGuard 経由で接続する](#5-docker--wireguard-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B) を利用します。

   > 💡 **重要**: 個人用や別組織の Tailnet に接続したままだと、VM の固定 IP（`192.168.201.x`）には到達できません。

______________________________________________________________________

## 2. GPU VM の作成と接続

### 空き確認とリクエスト (`/request`)

`#status` の常設ボード（**［自分の VM］** ボタン・ノード詳細メニュー）、または **`/status`** / **`/status mine`** / **`/status <ノード名>`** で空き状況を確認します。

```text
/request flavor:4060-1 duration:1d image:default
```

| 引数       | 必須 | 内容                                                                          |
| ---------- | ---- | ----------------------------------------------------------------------------- |
| `flavor`   | 必須 | 確保する GPU 枠（例: `4060-1`, `5070ti-1`, `4090-1`, `4090-2`, `radeon-set`） |
| `duration` | 任意 | 利用期限（`1h`〜`14d`、`m` / `h` / `d` / `w` 指定。*省略時は `1d`*）          |
| `image`    | 任意 | `default`（*省略時*：CLI・Docker・`uv`）／ `desktop`（GUI・RDP・Sunshine）    |
| `name`     | 任意 | 任意の識別名（*省略時は `alice-1` のような自動連番*）                         |

> *空きがあれば数十秒で起動し **固定 IP（`192.168.201.x`〜`203.x`）** が返ります。満杯時は **先着順（FIFO）** の予約（`create_queued`）となり、起動時に DM が届きます（1 人あたり同時保有上限は既定 **5 台**）。*

> ⚠️ **GPU 電力制限を変更しないでください**: 電源保護のため対象ノードでは Power Limit が自動設定・定期監視されています。`nvidia-smi -pl` 等で変更すると自動で規定値へリセットされ、警告が通知されます。

### 接続する（SSH・VSCode・リモートデスクトップ）

割り当てられた固定 IP へそのまま直接接続できます（`~/.ssh/config` の `ProxyCommand` 不要）。固定 IP は **`/destroy`** するまで変わりません。

```bash
ssh <ユーザー名>@<固定IP>
# 例: ssh alice@192.168.201.12
```

<details>
<summary>~/.ssh/config と VSCode (Remote - SSH) の設定例</summary>

```sshconfig
Host ml-1
    HostName 192.168.201.12
    User alice
    IdentityFile ~/.ssh/id_ed25519
```

1. VSCode に拡張機能 **Remote - SSH** を入れます。
2. 左下の接続アイコン → **Connect to Host...** から `ml-1`（または `alice@192.168.201.12`）を選択します。

</details>

- **リモートデスクトップ（*`image:desktop` のみ*）**:
  起動（および **`/start`**）のたびに**一時パスワード**が DM で届きます（再確認・再発行は **`/desktop vm:<VM名>`**）。

  - **RDP**: `<固定IP>:3389` に自分のユーザー名と一時パスワードで接続します。
  - **Sunshine / Moonlight**（*低遅延・3D 向け*）: [Moonlight](https://moonlight-stream.org/) に `<固定IP>` を追加し、*初回のみ* `https://<固定IP>:47990` で一時パスワードを使ってペアリングします。

  > *Tailscale 経由の Moonlight は **1080p60 で 15〜30 Mbps 程度** を目安にしてください（高すぎると帯域飽和の原因になります）。*

> *VM 内ではパスワードなしの **`sudo`**・**`apt install`**・**Docker**・**`sudo reboot`** を自由に使えます。他ユーザーの VM や管理ネットワークとはホスト側ファイアウォールと Tailscale ACL で隔離されています。*

______________________________________________________________________

## 3. フォルダ構成とデータの寿命

ログインして `ls ~` すると、用途別の領域がホーム直下にマウントされています。

| パス         | 特徴・用途                                        | `/shutdown` | `/clone`     | `/destroy` |
| ------------ | ------------------------------------------------- | ----------- | ------------ | ---------- |
| `~` (`/`)    | システム・コード・仮想環境・Docker イメージ       | 残る        | **複製**     | 消える     |
| `~/fast`     | 高速 SSD（*搭載機のみ*）。展開済み学習データ等    | 残る        | 空で新規作成 | 消える     |
| `~/hdd`      | 大容量 HDD（*搭載機のみ*）。中間ログ・一時保存    | 残る        | 空で新規作成 | 消える     |
| `~/nas`      | **自分専用の永続 NAS**（複数 VM で同時読み書き）  | **残る**    | 同じ領域     | **残る**   |
| `~/datasets` | **全員共有のデータセット置き場**（Sticky Bit 付） | **残る**    | 同じ領域     | **残る**   |

> ⚠️ **消えて困るコード・チェックポイント・成果物は `~/nas` に保存してください**（Btrfs 日次スナップショットで保護）。`~/datasets` には誰でも追加できますが、**編集・削除できるのは配置した本人だけ**です。

> *ローカルディスクはシンプロビジョニング（実際に書き込んだ容量分だけ消費）です。実使用量は **`/status mine`**、各 VM の実マウント状況は **`cat ~/README.txt`** で確認できます。*

______________________________________________________________________

## 4. 日常の VM 管理

```mermaid
stateDiagram-v2
    [*] --> create_queued: "/request (満杯)"
    [*] --> running: "/request (空きあり)"
    create_queued --> running: "空き発生で自動起動"
    running --> stopped: "/shutdown / 期限切れ"
    stopped --> running: "/start (空きあり)"
    stopped --> start_queued: "/start (満杯)"
    start_queued --> running: "空き発生で自動起動"
    stopped --> destroyed: "/destroy"
    running --> destroyed: "/destroy"
```

- **環境を残して GPU だけ返す（`/shutdown`）**:
  `/shutdown vm:alice-1` — ディスクと固定 IP を保ったまま停止します（期限切れ時も自動停止／1 時間前に DM 予告）。*`start_queued` 中に実行すると起動予約を取り消します。VM 内の `sudo poweroff` も 1 分以内に検知して解放されます。*
- **続きから再開する（`/start`）**:
  `/start vm:alice-1 duration:2d` — 停止中の VM を同じ固定 IP・ディスクで再開します（*マルチ GPU 機は `flavor:4090-4` のように枚数変更可。満杯時は起動予約*）。
- **期限を延ばす（`/extend`）**:
  `/extend vm:alice-1 duration:1d` — 予約待ちと競合しない範囲で最大期限（既定 14 日）まで延長できます。
- **ベース環境を複製する（`/clone`）**:
  `/clone source_vm:alice-1 new_name:exp2` — 停止中 VM の `/` を複製し、新しい固定 IP の `stopped` VM を作成します（`~/fast`・`~/hdd` は空）。
- **名前を変える（`/rename`）**:
  `/rename vm:alice-1 new_name:llm-exp` — 保有中の VM 名を変更します（`llm-exp` → `alice-llm-exp` に正規化／固定 IP 不変）。
- **完全に捨てる（`/destroy`）**:
  `/destroy vm:alice-1` — 確認ボタン（60 秒有効）後に VM とローカルディスクを完全消去し、IP を返却します（`~/nas`・`~/datasets` は残ります）。*上限 5 台のため不要な VM は破棄してください。*
- **SSH 公開鍵の管理（`/key`）**:
  `/key list`・`/key add key:"ssh-ed25519 ..."`・`/key remove fingerprint_or_id:SHA256:...` — 追加した鍵は稼働中 VM にも自動反映されます（最大 10 本・最後の 1 本は削除不可）。

______________________________________________________________________

## 5. Docker + WireGuard 経由で接続する

*ホスト PC で個人用や他組織の Tailnet を繋ぎっぱなしにしたい場合向けの任意オプションです。*

リポジトリ直下の [`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使い、**Docker コンテナ側だけで `ML Infra` に参加してローカル WireGuard（`127.0.0.1:51820/udp`）経由で `192.168.200.0/22` のみ転送**します。`ping`・SSH・VSCode・RDP・Moonlight すべて通常どおり固定 IP で繋がり、個人 Tailnet の経路とは競合しません。

<details>
<summary>事前準備（OS 別 Docker / WireGuard 導入）</summary>

`just` を入れると短縮コマンドが使えます。

- **macOS**: [Docker Desktop](https://www.docker.com/products/docker-desktop/)（または [OrbStack](https://orbstack.dev/)）＋ App Store の [WireGuard](https://apps.apple.com/app/wireguard/id1451685025)（GUI・`sudo` 不要）または `brew install wireguard-tools`、`brew install just`（任意）
- **Windows**: [Docker Desktop](https://www.docker.com/products/docker-desktop/)（WSL2）＋ [Git for Windows](https://gitforwindows.org/) ＋ Python 3.12+ ＋ [WireGuard for Windows](https://www.wireguard.com/install/)（`winget install WireGuard.WireGuard`）、`winget install Casey.Just`（任意）
- **Linux**: Docker Engine + Compose プラグイン ＋ `wireguard-tools`（Debian/Ubuntu: `sudo apt install -y wireguard-tools`、Fedora: `dnf`、Arch: `pacman`）

</details>

1. **ゲートウェイを起動する**

   ```bash
   just ts-up
   # just がない場合: python3 provision/tailscale_proxy/proxy_ctl.py up（Windows は python）
   ```

   *初回のみコンソールに `https://login.tailscale.com/...` が表示されます。タグ付き Auth Key は使わず、自分のアカウントで **`ML Infra`** を選択してログインしてください（2 回目以降は認証が永続化され即起動します）。*

2. **ホストの WireGuard トンネルを ON にする**

   - **macOS / Windows（GUI）**: 初回のみ `artifacts/ml-infra-wg.conf` を **「ファイルからトンネルをインポート」** してトグルを **ON** にします。
   - **Linux / macOS（CLI）**: `just ts-wg-up`

3. **疎通確認・接続する**

   ```bash
   ping -c 2 10.200.200.1     # Docker ゲートウェイ確認
   ssh alice@192.168.201.12   # 自分の VM へ接続
   ```

<details>
<summary>状態確認・停止・環境変数のカスタマイズ</summary>

```bash
just ts-status     # Tailscale + WireGuard の状態確認
just ts-logs       # ゲートウェイログ確認
just ts-wg-down    # トンネル停止（GUI はトグル OFF）
just ts-down       # コンテナ停止（認証と鍵は保持）
just ts-down -v    # 認証と鍵を初期化（次回 GUI 再インポート必要）
```

| 環境変数               | 既定値        | 用途                                       |
| ---------------------- | ------------- | ------------------------------------------ |
| `ML_WG_PORT`           | `51820`       | ホスト `127.0.0.1` の WireGuard UDP ポート |
| `ML_WG_MTU`            | `1280`        | WireGuard トンネル MTU                     |
| `ML_TS_PROXY_HOSTNAME` | `ml-infra-gw` | Tailnet 上のゲートウェイ名                 |

</details>

> ⚠️ **注意**: 生成される `artifacts/ml-infra-wg.conf` は秘密鍵を含むため共有・コミットしないでください。またホストの個人 Tailscale で **Exit Node** が有効だと経路が奪われるため、繋がらない場合は一時 OFF にしてください。

______________________________________________________________________

## 6. チャンネル使い分け・トラブル対応・コマンド早見表

### Discord チャンネル

| チャンネル  | 用途                                                              |
| ----------- | ----------------------------------------------------------------- |
| `#readme`   | 最小限の利用案内（`docs/discord-readme.md` に自動追従）           |
| `#status`   | 全ノード稼働状況の常設ボード・コマンド実行（通常投稿は自動削除）  |
| `#activity` | VM 起動・予約・停止・破棄の履歴（Bot 専用・メンション通知なし）   |
| `#general`  | 連絡・相談・雑談・コマンド実行・案内ピン留め                      |
| Bot DM      | 予約起動完了、期限間近・自動 `shutdown`、`desktop` 一時パスワード |

### よくあるトラブルと対処法

- **`192.168.201.x` にタイムアウトする**
  - *方法 A*: Tailscale アプリが **`ML Infra`** に切り替わっているか確認してください。
  - *方法 B*: `just ts-status` と WireGuard トンネル ON、`ping 10.200.200.1` を確認してください。
  - **`/status mine`** で対象 VM が `running` か確認してください（`stopped` なら `/start` で再開）。
- **`Permission denied (publickey)` が出る**
  - **`/key list`** で公開鍵の登録を確認し、なければ **`/key add`** で追加してください（`ssh -i ~/.ssh/id_ed25519 ...` で鍵明示も有効）。
- **DM が届かない**
  - サーバー設定の **ダイレクトメッセージ** を ON にし、現在状態は **`/status mine`**、`desktop` パスワードは **`/desktop <VM名>`** で確認できます。
- **`/extend` が拒否される**
  - 同じ GPU 枠を待つ予約がある場合は延長できません。成果物を `~/nas` へ退避し、期限後に再度 **`/start`** してください。

### コマンド早見表

| コマンド                                      | 説明                                                     |
| --------------------------------------------- | -------------------------------------------------------- |
| `/register`                                   | 初回登録・Tailscale メールアドレス変更                   |
| `/status [mine \| users \| <ノード名>]`       | 全体・自分の VM と容量・全ユーザー(*管理者*)・ノード詳細 |
| `/request <flavor> [duration] [image] [name]` | GPU VM の作成・起動（満杯時は予約）                      |
| `/shutdown <vm>`                              | VM 停止・GPU 解放（起動予約中なら予約取消）              |
| `/start <vm> [duration] [flavor]`             | 停止中 VM の再開（満杯時は起動予約）                     |
| `/extend <vm> <duration>`                     | 稼働中 VM の利用期限を延長                               |
| `/clone <source_vm> [new_name]`               | 停止中 VM の `/` を複製して新 VM を作成                  |
| `/rename <vm> <new_name>`                     | 自分の VM の名称を変更（固定 IP 不変）                   |
| `/destroy <vm>`                               | VM とローカルディスクを完全破棄（確認ボタンあり）        |
| `/desktop <vm>`                               | `desktop` VM の一時パスワード再発行                      |
| `/key list` / `/key add` / `/key remove`      | SSH 公開鍵の一覧表示・追加・削除                         |
