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

`#status` の常設ボード（**［自分の VM］**・**［現在の設定］** ボタン・ノード詳細メニュー）、または **`/status`** / **`/status mine`** / **`/status config`** / **`/status <ノード名>`** で空き状況や現在のクラスタ設定を確認します。

```text
/request flavor:4060-1 duration:1d image:default
```

| 引数       | 必須 | 内容                                                                                                                                                  |
| ---------- | ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `flavor`   | 必須 | 確保する枠（例: `4060-1`, `5070ti-1`, `3070-8`、GPU なしの `cpu-4` / `cpu-8` / `cpu-16`。各枠の合計 VRAM 量は `#status` / `/status` で確認）          |
| `duration` | 任意 | 利用期限（`m` / `h` / `d` / `w` 指定。現在の最小・既定・最大期間は **`/status config`** で確認）                                                      |
| `image`    | 任意 | `default`（*省略時*：CLI・Docker・`uv`）／ `desktop`（GUI・RDP・Sunshine。*GPU なし Flavor は `default` のみ*）                                       |
| `name`     | 任意 | 任意の識別名（*省略時は `alice-1` のような自動連番*）                                                                                                 |
| `vcpus`    | 任意 | カスタム vCPU 数（*省略時は Flavor 既定値。各 Flavor・ノードの最大割当可能コア数は `#status`・`/status config`・`/status <ノード名>` で確認*）        |
| `ram_gb`   | 任意 | カスタムメモリ容量 GB（*省略時は Flavor 既定値。各 Flavor・ノードの最大割当可能メモリ量は `#status`・`/status config`・`/status <ノード名>` で確認*） |
| `node`     | 任意 | 配置先ノードを指定（*省略時は空きノードを自動選択。補完候補には搭載 CPU 名を併記、満杯時はそのノード限定の予約に入ります*）                           |

> *空きがあれば数十秒で起動し **固定 IP（`192.168.201.x`〜`203.x`）** が返ります。満杯時は **先着順（FIFO）** の予約（`create_queued`）となり、起動時に DM が届きます（1 人あたりの同時保有上限や利用期間などの現在設定は **`/status config`** または `#status` の **［現在の設定］** ボタンで確認できます）。*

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
  VM 作成時に**初期パスワード**が DM で届きます。以降の **`/start`**・**`/restart`** ではパスワードは変更されずそのまま維持されます（忘れた場合などの再発行は **`/desktop vm:<VM名>`**）。

  - **RDP**: `<固定IP>:3389` に自分のユーザー名とパスワードで接続します。
  - **Sunshine / Moonlight**（*低遅延・3D 向け*）: [Moonlight](https://moonlight-stream.org/) に `<固定IP>` を追加し、*初回のみ* `https://<固定IP>:47990` でパスワードを使ってペアリングします。

  > *Tailscale 経由の Moonlight は **1080p60 で 15〜30 Mbps 程度** を目安にしてください（高すぎると帯域飽和の原因になります）。*

> *VM 内ではパスワードなしの **`sudo`**・**`apt install`**・**Docker**・**`sudo reboot`** を自由に使えます。自分の稼働中 VM 同士は別ノード間も含めて固定 IP で直接通信でき、他ユーザーの VM や管理ネットワークとはホスト側ファイアウォールと Tailscale ACL で隔離されています。*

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
  `/start vm:alice-1 duration:2d` — 停止中の VM を同じ固定 IP・ディスクで再開します（*同一ノード内で `flavor:3070-4` / `flavor:cpu-8` や `vcpus` / `ram_gb` の変更可。満杯時は起動予約*）。
- **Flavor や CPU / メモリ割り当てを変更する（`/change`）**:
  `/change vm:alice-1 vcpus:16 ram_gb:26` や `/change vm:alice-1 flavor:cpu-8` — 停止中・予約中・稼働中いずれの VM でも割り当てを変更できます（*稼働中は固定 IP・期限を維持したまま再起動して反映し、余剰を解放すれば他ユーザーの予約も即時起動します。`flavor` のみ指定するとその Flavor の既定値にリセットされます*）。
- **GPU と期限を保ったまま再起動する（`/restart`）**:
  `/restart vm:alice-1` — 稼働中の VM を Proxmox 側からクリーンに再起動します（*予約待ちに GPU 枠を奪われず、期限も維持されます。SSH 不能時やホスト側 VM 設定の反映にも利用できます*）。
- **期限を延ばす（`/extend`）**:
  `/extend vm:alice-1 duration:1d` — 予約待ちと競合しない範囲で最大期限（`/status config` で確認）まで延長できます。
- **ベース環境を複製する（`/clone`）**:
  `/clone source_vm:alice-1 new_name:exp2` — 停止中 VM の `/` を複製し、新しい固定 IP の `stopped` VM を作成します（`~/fast`・`~/hdd` は空）。
- **名前を変える（`/rename`）**:
  `/rename vm:alice-1 new_name:llm-exp` — 保有中の VM 名を変更します（`llm-exp` → `alice-llm-exp` に正規化／固定 IP 不変）。
- **完全に捨てる（`/destroy`）**:
  `/destroy vm:alice-1` — 確認ボタン（60 秒有効）後に VM とローカルディスクを完全消去し、IP を返却します（`~/nas`・`~/datasets` は残ります）。*1 人あたりの保有上限があるため不要な VM は破棄してください（現在の上限は `/status config` または `/status mine` で確認できます）。*
- **SSH 公開鍵の管理（`/key`）**:
  `/key list`・`/key add key:"ssh-ed25519 ..."`・`/key remove fingerprint_or_id:SHA256:...` — 追加した鍵は稼働中 VM にも自動反映されます（上限本数は `/status config` で確認・最後の 1 本は削除不可）。

______________________________________________________________________

## 5. Docker + WireGuard 経由で接続する

*ホスト PC で個人用や他組織の Tailnet を繋ぎっぱなしにしたい場合向けの任意オプションです。*

リポジトリ直下の [`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使い、**Docker コンテナの中だけで `ML Infra` に参加し、ローカルの WireGuard（`127.0.0.1:51820/udp`）経由で `192.168.200.0/22` 宛ての通信だけ転送**します。ホスト側の個人 Tailnet を切り替えることなく、`ping`・SSH・VSCode・RDP・Moonlight のすべてが固定 IP のまま利用できます。

![Docker + WireGuard ゲートウェイの仕組み](images/wireguard-overview.svg)

### ステップ 1: 必要なツールをインストールする（*初回のみ*）

お使いの OS に合わせて、**Docker**・**WireGuard**・**`uv`**・**`just`** の 4 つを準備します。

1. **Docker**

   - **Windows / macOS**: [Docker 公式ドキュメント](https://docs.docker.com) から **Docker Desktop** をインストールして起動しておきます（*macOS は [OrbStack](https://orbstack.dev/) でも動作します*）。
   - **Linux**: [Docker Engine 公式インストール手順](https://docs.docker.com/engine/install/) に従い、Docker Engine と Compose プラグインを導入します。

2. **WireGuard**

   - [WireGuard 公式インストールページ](https://www.wireguard.com/install/) からお使いの OS 向けパッケージを導入します。
   - **Windows**: 公式インストーラ（GUI アプリ）を導入します。
   - **macOS**: App Store の公式 WireGuard アプリ（GUI・`sudo` 不要）が簡単です（*CLI 派は `brew install wireguard-tools bash`*）。
   - **Linux**: `wireguard-tools` を導入します（例: Ubuntu / Debian は `sudo apt install -y wireguard-tools`、Fedora は `sudo dnf install -y wireguard-tools`、Arch は `sudo pacman -S wireguard-tools`）。

3. **`uv` と `just`**

   - [uv 公式インストール手順](https://docs.astral.sh/uv/getting-started/installation/) に従い `uv` を導入します（*`uv` が Python も自動で用意するため、別途 Python を入れなくて構いません*）。
   - 続けて `uv` 経由で `just` をインストールします。

   ```bash
   uv tool install rust-just
   ```

   > *`uv` や `just` を入れた直後にコマンドが見つからない場合は、ターミナルを開き直すか `uv tool update-shell` を実行してください。*

4. **（Windows のみ）Git for Windows**

   - リポジトリの取得と `just` の実行に [Git for Windows](https://gitforwindows.org/) が必要です（既定のインストール先で構いません）。

### ステップ 2: リポジトリを取得してゲートウェイを起動する

ターミナル（Windows は PowerShell または Git Bash）を開き、**Docker が起動していること**を確認してから以下を実行します。

```bash
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
uv run just ts-up
```

- **初回のみ**ターミナルに `https://login.tailscale.com/...` のログイン URL が表示されます。ブラウザで開き、自分のアカウントで **`ML Infra`** Tailnet を選択してログインしてください（*2 回目以降は認証情報が Docker ボリュームに保存され、自動で接続されます*）。
- 接続が完了すると、リポジトリ内の **`artifacts/ml-infra-wg.conf`** が自動生成されます。

### ステップ 3: `artifacts/ml-infra-wg.conf` をインポートして接続する

生成された **`artifacts/ml-infra-wg.conf`** を WireGuard に読み込ませます（*インポートは初回のみ*）。

#### Windows

1. **WireGuard** アプリを起動します。
2. 左下の **「トンネルのインポート」**（英語 UI: *Import tunnel(s) from file*）をクリックし、`ml-infra\artifacts\ml-infra-wg.conf` を選択します（*初回のみ*）。
3. 一覧に **`ml-infra-wg`** が追加されたら、右側の **「有効化」**（*Activate*）をクリックします。
4. 状態が緑色の **「有効」** になり、**「直近のハンドシェイク」** と送受信データが表示されれば接続完了です。

![Windows 版 WireGuard のインポートと有効化手順](images/wireguard-windows.svg)

#### macOS

1. **WireGuard** アプリを起動します。
2. 左下の **`+`** → **「ファイルからトンネルをインポート...」**（`⌘O`）を選び、`ml-infra/artifacts/ml-infra-wg.conf` を選択します（*初回のみ*）。
3. **`ml-infra-wg`** を選び **「有効化」** をクリックします（*初回に macOS の VPN 構成追加ダイアログが出たら **「許可」** を選択*）。
4. 状態が緑色の **「有効」** になり、`エンドポイント: 127.0.0.1:51820` と **「直近のハンドシェイク」** が表示されれば接続完了です。

![macOS 版 WireGuard のインポートと接続完了画面](images/wireguard-macos.jpg)

> *CLI で切り替えたい場合は、`brew install wireguard-tools bash` の後に `uv run just ts-wg-up` / `uv run just ts-wg-down` も使えます。*

#### Linux

1. `ml-infra` ディレクトリで以下を実行します（`sudo` パスワードが求められます）。

   ```bash
   uv run just ts-wg-up
   ```

2. `artifacts/ml-infra-wg.conf` が自動で `wg-quick` に適用され、`192.168.200.0/22` 宛ての経路だけが追加されます。

![Linux ターミナルでの起動・接続・疎通確認の流れ](images/wireguard-linux.svg)

> *GUI で管理したい場合は、デスクトップ環境のネットワーク設定（Ubuntu なら **設定 → ネットワーク → VPN の `+` → ファイルからインポート**）から `artifacts/ml-infra-wg.conf` を読み込むこともできます。*

### ステップ 4: 疎通確認と接続する

ゲートウェイ（`10.200.200.1`）へ `ping` が返れば準備完了です。そのまま自分の GPU VM の固定 IP へ接続できます。

```bash
# macOS / Linux
ping -c 2 10.200.200.1
# Windows（PowerShell / コマンドプロンプト）
ping -n 2 10.200.200.1

# 自分の VM へ接続
ssh alice@192.168.201.12
```

> *2 回目以降は `artifacts/ml-infra-wg.conf` の再インポートは不要です。コンテナが動いていれば WireGuard を有効化するだけ、コンテナを止めていた場合は `uv run just ts-up` のあとに WireGuard を有効化するだけで繋がります。*

<details>
<summary>状態確認・停止・環境変数のカスタマイズ</summary>

```bash
uv run just ts-status     # Tailscale + WireGuard の状態確認
uv run just ts-logs       # ゲートウェイログ確認
uv run just ts-wg-down    # トンネル停止（GUI は「無効化」をクリック）
uv run just ts-down       # コンテナ停止（認証と鍵は保持）
uv run just ts-down -v    # 認証と鍵を初期化（次回 GUI 再インポート必要）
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

| チャンネル  | 用途                                                             |
| ----------- | ---------------------------------------------------------------- |
| `#readme`   | 最小限の利用案内（`docs/discord-readme.md` に自動追従）          |
| `#status`   | 全ノード稼働状況の常設ボード・コマンド実行（通常投稿は自動削除） |
| `#activity` | VM 起動・予約・停止・破棄の履歴（Bot 専用・メンション通知なし）  |
| `#general`  | 連絡・相談・雑談・コマンド実行・案内ピン留め                     |
| Bot DM      | 予約起動完了、期限間近・自動 `shutdown`、`desktop` パスワード    |

### よくあるトラブルと対処法

- **`192.168.201.x` にタイムアウトする**
  - *方法 A*: Tailscale アプリが **`ML Infra`** に切り替わっているか確認してください。
  - *方法 B*: `uv run just ts-status` と WireGuard トンネル ON、`ping 10.200.200.1` を確認してください。
  - **`/status mine`** で対象 VM が `running` か確認してください（`stopped` なら `/start` で再開）。
- **`Permission denied (publickey)` が出る**
  - **`/key list`** で公開鍵の登録を確認し、なければ **`/key add`** で追加してください（`ssh -i ~/.ssh/id_ed25519 ...` で鍵明示も有効）。
- **`WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!` が出る**
  - `/destroy` 後に別の新しい VM へ同じ固定 IP が再割り当てされた場合（または `/clone` 後の初回起動など）は新しい SSH ホスト鍵になるため、手元 PC で `ssh-keygen -R <固定IP>` を実行してから再接続してください（同一 VM の再起動ではホスト鍵が維持されます）。
- **DM が届かない**
  - サーバー設定の **ダイレクトメッセージ** を ON にし、現在状態は **`/status mine`**、`desktop` パスワードは **`/desktop <VM名>`** で確認できます。
- **`/extend` が拒否される**
  - 同じ GPU 枠を待つ予約がある場合は延長できません。成果物を `~/nas` へ退避し、期限後に再度 **`/start`** してください。

### コマンド早見表

| コマンド                                                              | 説明                                                                                                         |
| --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `/register`                                                           | 初回登録・Tailscale メールアドレス変更                                                                       |
| `/status [mine \| config \| users \| <ノード名>]`                     | 全体・自分の VM と容量・現在設定・全ユーザー(*管理者*)・ノード詳細                                           |
| `/request <flavor> [duration] [image] [name] [vcpus] [ram_gb] [node]` | VM の作成・起動（`cpu-*` で GPU なし可、`vcpus`/`ram_gb` でカスタム可、`node` で配置先指定可、満杯時は予約） |
| `/shutdown <vm>`                                                      | VM 停止・GPU 解放（起動予約中なら予約取消）                                                                  |
| `/start <vm> [duration] [flavor] [vcpus] [ram_gb]`                    | 停止中 VM の再開（同一ノード内で Flavor・vCPU/RAM 変更可、満杯時は起動予約）                                 |
| `/change <vm> [flavor] [vcpus] [ram_gb]`                              | VM の Flavor や vCPU / メモリ割り当てを変更（稼働中は期限維持で再起動反映）                                  |
| `/restart <vm>`                                                       | 稼働中 VM を GPU・期限を保持したまま Proxmox 側から再起動                                                    |
| `/extend <vm> <duration>`                                             | 稼働中 VM の利用期限を延長                                                                                   |
| `/clone <source_vm> [new_name]`                                       | 停止中 VM の `/` を複製して新 VM を作成                                                                      |
| `/rename <vm> <new_name>`                                             | 自分の VM の名称を変更（固定 IP 不変）                                                                       |
| `/destroy <vm>`                                                       | VM とローカルディスクを完全破棄（確認ボタンあり）                                                            |
| `/desktop <vm>`                                                       | `desktop` VM のパスワード再発行                                                                              |
| `/key list` / `/key add` / `/key remove`                              | SSH 公開鍵の一覧表示・追加・削除                                                                             |
