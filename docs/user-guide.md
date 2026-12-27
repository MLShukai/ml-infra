# 利用者ガイド (`ml-infra` / ML GPU クラスタ)

このガイドは、Discord から自分専用の GPU VM を確保して SSH・VSCode・リモートデスクトップで利用し、使い終わったら返却・再利用するまでの一連の流れをまとめたものです。

`#ml-readme` に自動投稿される最小限の案内は [`docs/discord-readme.md`](discord-readme.md)、`#ml-general` ピン留め用の 1 画面サマリーは [`specs/12_user_guide.md`](../specs/12_user_guide.md) を参照してください。

## 目次

- [全体の流れ](#%E5%85%A8%E4%BD%93%E3%81%AE%E6%B5%81%E3%82%8C)
- [コマンド早見表](#%E3%82%B3%E3%83%9E%E3%83%B3%E3%83%89%E6%97%A9%E8%A6%8B%E8%A1%A8)
- [ステップ 0: 事前準備（初回のみ）](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-0-%E4%BA%8B%E5%89%8D%E6%BA%96%E5%82%99%E5%88%9D%E5%9B%9E%E3%81%AE%E3%81%BF)
  - [1. SSH 鍵ペアを用意する](#1-ssh-%E9%8D%B5%E3%83%9A%E3%82%A2%E3%82%92%E7%94%A8%E6%84%8F%E3%81%99%E3%82%8B)
  - [2. Tailscale を導入し、`ML Infra` Tailnet に切り替える前提を知る](#2-tailscale-%E3%82%92%E5%B0%8E%E5%85%A5%E3%81%97ml-infra-tailnet-%E3%81%AB%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%82%8B%E5%89%8D%E6%8F%90%E3%82%92%E7%9F%A5%E3%82%8B)
  - [3. Discord の DM 受信を有効にする](#3-discord-%E3%81%AE-dm-%E5%8F%97%E4%BF%A1%E3%82%92%E6%9C%89%E5%8A%B9%E3%81%AB%E3%81%99%E3%82%8B)
- [ステップ 1: 初回登録 (`/register`) と `ML Infra` Tailnet 参加・切替](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-1-%E5%88%9D%E5%9B%9E%E7%99%BB%E9%8C%B2-register-%E3%81%A8-ml-infra-tailnet-%E5%8F%82%E5%8A%A0%E5%88%87%E6%9B%BF)
- [ステップ 2: 空き状況の確認と GPU VM の作成 (`/request`)](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-2-%E7%A9%BA%E3%81%8D%E7%8A%B6%E6%B3%81%E3%81%AE%E7%A2%BA%E8%AA%8D%E3%81%A8-gpu-vm-%E3%81%AE%E4%BD%9C%E6%88%90-request)
- [ステップ 3: VM への接続と開発](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-3-vm-%E3%81%B8%E3%81%AE%E6%8E%A5%E7%B6%9A%E3%81%A8%E9%96%8B%E7%99%BA)
- [ステップ 4: フォルダ構成とデータの寿命](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-4-%E3%83%95%E3%82%A9%E3%83%AB%E3%83%80%E6%A7%8B%E6%88%90%E3%81%A8%E3%83%87%E3%83%BC%E3%82%BF%E3%81%AE%E5%AF%BF%E5%91%BD)
- [ステップ 5: 日常の VM 管理（停止・再開・延長・複製・破棄・鍵管理）](#%E3%82%B9%E3%83%86%E3%83%83%E3%83%97-5-%E6%97%A5%E5%B8%B8%E3%81%AE-vm-%E7%AE%A1%E7%90%86%E5%81%9C%E6%AD%A2%E5%86%8D%E9%96%8B%E5%BB%B6%E9%95%B7%E8%A4%87%E8%A3%BD%E7%A0%B4%E6%A3%84%E9%8D%B5%E7%AE%A1%E7%90%86)
- [（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B)
- [Discord チャンネルの使い分け](#discord-%E3%83%81%E3%83%A3%E3%83%B3%E3%83%8D%E3%83%AB%E3%81%AE%E4%BD%BF%E3%81%84%E5%88%86%E3%81%91)
- [よくあるトラブルと対処法](#%E3%82%88%E3%81%8F%E3%81%82%E3%82%8B%E3%83%88%E3%83%A9%E3%83%96%E3%83%AB%E3%81%A8%E5%AF%BE%E5%87%A6%E6%B3%95)

## 全体の流れ

```mermaid
flowchart LR
    A["0. 事前準備<br/>SSH鍵・Tailscale・DM許可"] --> B["1. /register<br/>初回登録"]
    B --> C["2. Tailnet 参加<br/>ML Infra を選択 / Switch"]
    C --> D["3. /request<br/>GPU VM 作成・予約"]
    D --> E["4. 接続して開発<br/>SSH / VSCode / RDP・Sunshine"]
    E --> F["5. /shutdown<br/>環境を残してGPU返却"]
    F --> G["/start で再開<br/>または /clone で複製"]
    F --> H["不要なら /destroy<br/>VM破棄 (~/nasは残る)"]
```

> **最初に知っておくポイント（Tailscale の `ML Infra` 切替）**
> すでに個人用アカウントや別組織の Tailnet で Tailscale を使っている場合でも、ML GPU クラスタは **別の Tailnet（`ML Infra`）** として参加します。VM に接続するときは、Tailscale ログイン画面で **`ML Infra`** を選択するか、アプリメニューから **`ML Infra` へ Switch（切替）** してください（普段の Tailnet へ戻したいときも Switch でいつでも切り替えられます）。ホスト PC の Tailnet を切り替えずに使いたい場合は、[（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B) も利用できます。

______________________________________________________________________

## ステップ 0: 事前準備（初回のみ）

`/register` を実行する前に、手元の PC で次の 3 点を準備します。

### 1. SSH 鍵ペアを用意する

すでに `ed25519` 等の SSH 鍵を持っている場合はそのまま使えます。まだない場合は手元の PC で作成します。

```bash
# macOS / Linux / Windows PowerShell 共通
ssh-keygen -t ed25519 -C "your-name@laptop"
```

作成後、公開鍵（`.pub` の方）の中身をコピーしておきます（秘密鍵 `id_ed25519` は絶対に共有しないでください）。

```bash
# macOS / Linux
cat ~/.ssh/id_ed25519.pub

# Windows PowerShell
Get-Content $HOME\.ssh\id_ed25519.pub
```

> 対応している鍵形式: `ssh-ed25519`、`ecdsa-sha2-nistp256/384/521`、`sk-ssh-ed25519@openssh.com`、`sk-ecdsa-sha2-nistp256@openssh.com`、`ssh-rsa`

### 2. Tailscale を導入し、`ML Infra` Tailnet に切り替える前提を知る

貸し出し VM へは **`ML Infra` Tailnet** 経由で接続します。

1. 手元の PC に [Tailscale](https://tailscale.com/download) をインストールし、利用するアカウント（Google / Microsoft / GitHub 等）を用意します。このアカウントの **メールアドレス** を次の `/register` で入力します。
2. **重要（接続方法は 2 通り）**: すでに自分の個人 Tailnet や別アカウントで Tailscale を使っている場合でも、今回参加する **`ML Infra`** はそれらとは別の独立した Tailnet です。接続方法は次の 2 つから選べます。
   - **方法 A（通常）**: 手元の Tailscale アプリで **`ML Infra`** を選択／**Switch（切替）** して接続します。
   - **方法 B（Docker + ローカル WireGuard 経由）**: ホスト PC の Tailnet を切り替えずに使いたい場合は、Docker コンテナ側だけで `ML Infra` に参加し、ローカル WireGuard トンネルで `192.168.200.0/22` だけを転送します。`ping`・SSH・VSCode・ブラウザ・RDP・Sunshine / Moonlight すべて VM の固定 IP（`192.168.201.x`）そのままで繋がります（手順は [（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B)）。

### 3. Discord の DM 受信を有効にする

予約していた VM が自動起動したときの案内、期限 1 時間前の通知、リモートデスクトップの一時パスワードなどは **Bot からの DM** で届きます。

- 対象 Discord サーバー名を右クリック → **プライバシー設定** → **ダイレクトメッセージ** を **ON** にしてください。
- 事前に管理者から `ml-user` ロールが付与されている必要があります。

______________________________________________________________________

## ステップ 1: 初回登録 (`/register`) と `ML Infra` Tailnet 参加・切替

1. Discord の `#ml-general` または `#ml-status` で `/register` を実行します（コマンドの返信はすべて **本人にしか見えない ephemeral メッセージ** なのでチャンネルは汚れません）。
2. ポップアップ（モーダル）が開くので、以下を入力して送信します。
   - **ユーザー名**：英小文字で始まり、英小文字・数字・`_`・`-` の 2〜21 文字（例: `alice`）。登録後の変更はできません。
   - **SSH 公開鍵**：ステップ 0 でコピーした公開鍵（1 行に 1 本、複数行でまとめて登録可。最大 10 本）。
   - **Tailscale メールアドレス**：Tailscale にログインしているメールアドレス。
3. 送信すると自分専用の NAS 個人領域（`~/nas`）が自動作成され、テスト用 DM が届きます。
4. **`ML Infra` Tailnet へ参加し、接続方法（方法 A または 方法 B）を選ぶ**：
   - まだ `ML Infra` に参加していない場合は、管理者から Tailscale の招待リンク／メールが届くので承認して参加します。
   - **方法 A（通常：PC の Tailscale を `ML Infra` へ切り替えて接続）**：
     - 初回ログイン時に Tailnet 選択画面が出たら、個人用ではなく **`ML Infra`** を選択してログインしてください。
     - すでに別の Tailnet（個人用や別組織など）に接続中の場合は、タスクバー／メニューバーの Tailscale アイコン → **アカウント（または Switch）** から **`ML Infra`** に切り替えてください（切り替えないと `192.168.201.x` へ接続できません）。
     - CLI を使っている場合は `tailscale switch --list` で一覧を確認し、`tailscale switch <ML InfraのIDまたはアカウント>` で切り替えられます。
   - **方法 B（任意：ホストの Tailnet を切り替えずに Docker + WireGuard 経由で接続）**：
     - 個人 Tailnet を繋ぎっぱなしにしたい場合は、[`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使って Docker コンテナ側だけで `ML Infra` に参加し、ローカル WireGuard トンネル経由で `192.168.200.0/22` へ直接アクセスできます。詳しい手順は [（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B) を参照してください。

> Tailscale のメールアドレスを後から変更したいときは、再度 `/register` を実行してメールアドレスだけ書き換えます（ユーザー名は変更不可）。

______________________________________________________________________

## ステップ 2: 空き状況の確認と GPU VM の作成 (`/request`)

### 1. 空き GPU 枠（Flavor）を確認する

- `#ml-status` チャンネルの常設ボードで、全ノードの空き GPU と予約待ち件数を確認できます。
  - ボード下部の **［自分の VM］** ボタンで自分の VM 一覧（台数・各 VM のディスク実使用量・合計）、セレクトメニューで各ノードの詳細を確認できます。
- どのチャンネルからでも `/status`（全体）、`/status mine`（自分の VM・ディスク使用量一覧）、`/status <ノード名>` で確認できます（管理者は `/status users` で全ユーザー別・全体の VM 数とディスク使用量を確認可能）。

### 2. VM をリクエストする

```text
/request flavor:4060-1 duration:1d image:default
```

| 引数       | 必須 | 説明                                                                          |
| ---------- | ---- | ----------------------------------------------------------------------------- |
| `flavor`   | 必須 | 確保する GPU 枠（例: `4060-1`, `5070ti-1`, `4090-1`, `4090-2`, `radeon-set`） |
| `duration` | 任意 | 利用期限（`1h`〜`14d`、`h` / `d` / `w` 指定。省略時は既定 `1d`）              |
| `image`    | 任意 | VM イメージ種別（省略時は `default`）                                         |
| `name`     | 任意 | 任意の識別名（省略時は自動連番。例: `alice-1`）                               |

#### イメージ種別（`image`）の選び方

| イメージ  | 用途                         | プリインストール内容                                                | ホーム直下 NAS マウント    |
| --------- | ---------------------------- | ------------------------------------------------------------------- | -------------------------- |
| `default` | 通常の機械学習・開発（推奨） | Debian 13 + GPU ドライバ (`nvidia-smi` / `amd-smi`) + Docker + `uv` | `~/nas`・`~/datasets` あり |
| `desktop` | GUI・3D・VRChat / Resonite   | `default` + GNOME (Wayland) + RDP + Sunshine                        | `~/nas`・`~/datasets` あり |

> **注意**: 電源容量保護のため、マルチ GPU サーバー等の対象ノードでは GPU 電力制限（Power Limit）が自動適用・定期監視されています。`nvidia-smi -pl` 等で制限を変更しないでください（変更を検知した場合は自動で規定値へリセットされ、警告が通知されます）。

- **空きがある場合**：数十秒で専用 VM が起動し、**固定 IP（`192.168.201.x`〜`203.x`）** と `ssh` コマンドが返信されます。
- **満杯の場合**：予約待ち（`create_queued`）として登録され、固定 IP が先行確保されます。枠が空き次第、**先着順（FIFO）** で自動起動して DM が届きます。
- 1 人あたり同時に保持できる VM には上限（既定 **5 台**、停止中・予約中を含む。管理者が `/config` で変更可）があります。

______________________________________________________________________

## ステップ 3: VM への接続と開発

**方法 A（Tailscale を `ML Infra` に切替済み）** でも **方法 B（Docker + ローカル WireGuard トンネル ON 済み）** でも、割り当てられた固定 IP（`192.168.201.x`）へそのまま直接接続できます（`~/.ssh/config` の `ProxyCommand` なども不要です）。この固定 IP は `/shutdown` や `/start` を繰り返しても **`/destroy` するまで変わりません**。

### SSH 接続

```bash
ssh <ユーザー名>@<固定IP>
# 例: ssh alice@192.168.201.12
```

よく使う VM は `~/.ssh/config` に書いておくと、SSH も VSCode もそのまま使えます。

```sshconfig
Host ml-1
    HostName 192.168.201.12
    User alice
    IdentityFile ~/.ssh/id_ed25519
```

### VSCode (Remote - SSH)

1. VSCode に拡張機能 **Remote - SSH** を入れます。
2. 左下の接続アイコン → **Connect to Host...** から `~/.ssh/config` に書いた `ml-1`（または `alice@192.168.201.12`）を選ぶだけで接続できます。

### リモートデスクトップ (`image:desktop` のみ)

`image:desktop` で作成した VM が起動すると、固定 IP と **今回の起動専用の一時パスワード** が DM で届きます（`/start` のたびに新しいパスワードが発行されます）。

- **RDP（一般作業向け）**
  - Windows の「リモート デスクトップ接続」または macOS の「Windows App」で `<固定IP>:3389` に接続し、自分のユーザー名と一時パスワードを入力します。
- **Sunshine / Moonlight（GPU ハードウェアエンコード・低遅延・3D 向け）**
  - 手元の PC に [Moonlight](https://moonlight-stream.org/) を入れ、`<固定IP>` を追加します。
  - **初回のみ** ブラウザで `https://<固定IP>:47990` を開き、一時パスワードでログインして Moonlight の PIN ペアリングを行います。ディスクが残るため、`/shutdown` → `/start` 後の再ペアリングは不要です。
  - Tailscale 経由の接続では、Moonlight のビットレートは **1080p60 で 15〜30 Mbps 程度** を目安にしてください（高すぎる設定は帯域飽和やフレームドロップの原因になります）。
- パスワードを確認・再発行したいときは `/desktop vm:<VM名>` を実行します。

### VM 内での自由度とセキュリティ境界

- VM 内ではパスワードなしの **`sudo`**、**`apt install`**、**Docker**、**`sudo reboot`** を自由に使えます。
- 他の利用者の VM や管理ネットワークへの通信はホスト側のファイアウォールと Tailscale ACL で隔離されており、稼働中 VM へ接続できるのは所有者本人（および管理者）だけです。

______________________________________________________________________

## ステップ 4: フォルダ構成とデータの寿命

`default` / `desktop` VM にログインして `ls ~` すると、用途別の領域がホーム直下に自動マウントされています。

| パス         | 特徴・向いている用途                           | `/shutdown` | `/clone`           | `/destroy` |
| ------------ | ---------------------------------------------- | ----------- | ------------------ | ---------- |
| `~` (`/`)    | システム・コード・仮想環境・Docker イメージ    | 残る        | **丸ごとコピー**   | 消える     |
| `~/fast`     | 高速追加 SSD（搭載ノードのみ）。展開済みデータ | 残る        | 空で新規作成       | 消える     |
| `~/hdd`      | 大容量追加 HDD（搭載ノードのみ）。大きなログ等 | 残る        | 空で新規作成       | 消える     |
| `~/nas`      | **自分専用の永続 NAS**（複数 VM で同時共有可） | **残る**    | 同じ領域をマウント | **残る**   |
| `~/datasets` | **全員共有のデータセット置き場**               | **残る**    | 同じ領域をマウント | **残る**   |

- **消えて困るコード・チェックポイント・学習成果物は `~/nas` に保存してください**（Btrfs 日次スナップショットで保護されています）。
- `~/datasets` には誰でも新しいデータセットを配置・読み込みできますが、**編集・削除できるのは配置した本人だけ** です（Sticky Bit 保護）。
- ローカルディスク（`~`・`~/fast`・`~/hdd`）はシンプロビジョニング（ZFS sparse / LVM-thin ＋ TRIM）で確保されるため、Flavor の上限サイズ（例: 120GB〜300GB）を丸ごと占有するのではなく、**実際に書き込んだ容量分だけ**物理ストレージを消費します。自分の各 VM のディスク実使用量と合計は `/status mine` で確認できます。不要な巨大ファイルや使い終わった VM はこまめに削除・`/destroy` してください。
- VM 起動時には、その VM の実マウント状況と基本メモをまとめた簡易ガイドがホーム直下に自動配置されます。端末から `cat ~/README.txt` でいつでも確認できます。

______________________________________________________________________

## ステップ 5: 日常の VM 管理（停止・再開・延長・複製・破棄・鍵管理）

```mermaid
stateDiagram-v2
    [*] --> create_queued: "/request (満杯時)"
    [*] --> running: "/request (空きあり)"
    create_queued --> running: "空き発生で自動起動"
    create_queued --> destroyed: "/destroy (予約取消)"
    running --> stopped: "/shutdown または期限切れ"
    stopped --> running: "/start (空きあり)"
    stopped --> start_queued: "/start (満杯時)"
    start_queued --> running: "空き発生で自動起動"
    start_queued --> stopped: "/shutdown (起動予約取消)"
    stopped --> destroyed: "/destroy"
    running --> destroyed: "/destroy"
```

### 1. 環境を残して GPU だけ返す (`/shutdown`)

```text
/shutdown vm:alice-1
```

- VM を安全にシャットダウンし、GPU だけをクラスタへ返却します。ディスク（`/`・`~/fast`・`~/hdd`）と固定 IP はそのまま残ります。
- 利用期限が来ると自動で `/shutdown` されます（期限の 1 時間前に DM で予告が届きます）。
- 起動予約中（`start_queued`）の VM に `/shutdown` すると起動予約だけを取り消せます。
- VM 内で `sudo poweroff` を実行した場合も、1 分以内に自動検知して `stopped` に揃え GPU を解放します。

### 2. 続きから再開する (`/start`)

```text
/start vm:alice-1 duration:2d
# マルチ GPU 機で枚数を変えて再開したい場合
/start vm:alice-1 duration:1d flavor:4090-4
```

- 停止中（`stopped`）の VM を前回と同じ固定 IP・ディスクのまま再開します。
- そのノードに空きがなければ起動予約（`start_queued`）になり、空き次第自動で起動して DM が届きます。

### 3. 稼働中の期限を延ばす (`/extend`)

```text
/extend vm:alice-1 duration:1d
```

- 予約待ちと競合しない場合に限り、最大期限（既定 14 日）の範囲で延長できます。

### 4. ベース環境を複製する (`/clone`)

```text
/clone source_vm:alice-1 new_name:exp2
```

- よく使う環境を構築した VM を `/shutdown` しておき、`/clone` するとシステムディスク（`/`）を複製して新しい VM（新しい固定 IP・`stopped` 状態）を作れます。
- 巨大な一時データのコピーを避けるため、`~/fast` と `~/hdd` は新しい空の領域が割り当てられます。

### 5. VM の名称を変更する (`/rename`)

```text
/rename vm:alice-1 new_name:llm-exp
```

- 保有中の自分の VM（`running`・`stopped`・`create_queued`・`start_queued`）の名称を変更します。
- `new_name` に `llm-exp` のように識別名だけを指定すると `<ユーザー名>-llm-exp` に正規化されます（固定 IP やディスク内容は変わりません）。

### 6. 不要になった VM を完全に消す (`/destroy`)

```text
/destroy vm:alice-1
```

- 60 秒間有効な確認ボタンが表示されます。確定すると VM 本体とローカルディスク（`/`・`~/fast`・`~/hdd`）が完全消去され、固定 IP が返却されます（`~/nas` と `~/datasets` は消えません）。
- 1 人 5 台の上限があるため、使い終わった VM はこまめに `/destroy` してください。

### 7. SSH 公開鍵を追加・確認・削除する (`/key`)

```text
/key list
/key add key:"ssh-ed25519 AAAA... alice@new-pc"
/key remove fingerprint_or_id:SHA256:...
```

- `/key add` で追加した鍵は、保有中の稼働中 VM にも自動で反映されます（最大 10 本）。
- ロックアウト防止のため、最後の 1 本は削除できません。

______________________________________________________________________

## （任意）ホストの Tailnet を切り替えずに Docker 経由で接続する

個人用や別組織の Tailnet をホスト PC で繋ぎっぱなしにしたい場合は、リポジトリ直下の [`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使って **Docker コンテナ側だけで `ML Infra` Tailnet に参加し、ローカル WireGuard トンネル（`127.0.0.1:51820/udp`）経由で `192.168.200.0/22` だけを転送**できます。

- **一般的なネットワークと同じ感覚で利用可能**: `ping`（ICMP）・SSH（`ProxyCommand` 不要）・VSCode Remote-SSH・ブラウザ・RDP・Sunshine / Moonlight（UDP 含む）すべてが VM の固定 IP（`192.168.201.x`）そのままで繋がります。
- **普段の Tailnet と共存**: WireGuard は `192.168.200.0/22` のみを受け持つため、ホスト側 Tailscale の `100.64.0.0/10` やインターネット通信・DNS 設定と競合しません。
- **認証とセキュリティの前提**:
  - `ml-infra` の Tailscale ACL は `/register` で登録した個人メールアドレス単位で許可しています。コンテナ認証時は **タグ付き Auth Key を使わず**、表示される URL から自分のアカウントで **`ML Infra`** Tailnet を選択してください。
  - ホスト公開ポートは **`127.0.0.1:51820/udp`（ループバックのみ）** に限定されています。`0.0.0.0` に広げないでください。生成される `artifacts/ml-infra-wg.conf` には秘密鍵が含まれるため共有・コミットしないでください（`artifacts/` は `.gitignore` 済み）。

### 1. 事前準備（OS 別インストール方法）

手元の PC に Docker と WireGuard クライアントを導入します（`just` を入れると短縮コマンドが使えます）。

- **macOS**

  - Docker: [Docker Desktop](https://www.docker.com/products/docker-desktop/) または [OrbStack](https://orbstack.dev/)
  - WireGuard（どちらか一方）:
    - **GUI アプリ（おすすめ・`sudo` 不要）**: App Store から [WireGuard](https://apps.apple.com/app/wireguard/id1451685025) をインストール
    - **CLI (`wg-quick`)**: `brew install wireguard-tools`
  - `just`（任意）: `brew install just`

- **Windows**

  - Docker: [Docker Desktop](https://www.docker.com/products/docker-desktop/)（WSL2 バックエンド）
  - シェル・補助ツール: [Git for Windows](https://gitforwindows.org/)（`justfile` のシェルとして使用）、Python 3.12+、`just`（任意: `winget install Casey.Just`）
  - WireGuard: [WireGuard for Windows](https://www.wireguard.com/install/) をインストール（または `winget install WireGuard.WireGuard`）

- **Linux**

  - Docker: Docker Engine + Docker Compose プラグイン、`just`（任意）
  - WireGuard（`wireguard-tools`）:
    - Debian / Ubuntu: `sudo apt update && sudo apt install -y wireguard-tools`
    - Fedora: `sudo dnf install -y wireguard-tools`
    - Arch Linux: `sudo pacman -S wireguard-tools`

### 2. ゲートウェイ起動と WireGuard 接続

1. ゲートウェイを起動します（**ビルド・起動 → 初回 Tailscale ログイン待機 → `artifacts/ml-infra-wg.conf` 自動生成**まで一発で進みます）。

   ```bash
   just ts-up
   # just がない場合: python3 provision/tailscale_proxy/proxy_ctl.py up（Windows は python）
   ```

   - **初回のみ**: コンソールに `https://login.tailscale.com/...` が表示されるので、ブラウザで開いて自分のアカウントで **`ML Infra`** Tailnet を選択してログインしてください。状態は Docker ボリュームに永続化されるため、2 回目以降はログイン不要で即完了します。

2. ホストの WireGuard トンネルを ON にします。

   - **macOS / Windows（GUI アプリ）**: 初回のみ WireGuard アプリの **「ファイルからトンネルをインポート」** で `artifacts/ml-infra-wg.conf` を読み込み、トグルを **ON（有効化）** にします（鍵はボリュームに永続化されるため、2 回目以降はトグル ON/OFF だけで使えます）。

   - **Linux / macOS（CLI）**:

     ```bash
     just ts-wg-up
     ```

3. 疎通確認と接続を行います。

   ```bash
   ping -c 2 10.200.200.1     # ホスト ↔ Docker ゲートウェイの疎通確認
   ping -c 2 192.168.201.12   # 稼働中の自分の VM への疎通確認
   ssh alice@192.168.201.12   # SSH・VSCode・RDP・Moonlight すべて通常どおり IP 指定で接続可
   ```

### 3. 状態確認・停止・カスタマイズ・リセット

- **接続状態（Tailscale + WireGuard `wg0`）とログの確認**:

  ```bash
  just ts-status
  just ts-logs
  ```

- **停止・リセット**:

  ```bash
  # CLI の場合はトンネルを落とす（GUI アプリの場合はトグル OFF）
  just ts-wg-down

  # コンテナ停止（Tailscale 認証と WireGuard 鍵は保持）
  just ts-down

  # 認証状態と WireGuard 鍵を初期化する場合（次回 just ts-up 後に GUI へ再インポートが必要）
  just ts-down -v
  ```

- **主な環境変数**（必要に応じて上書き可）:

  | 環境変数               | 既定値        | 用途                                       |
  | ---------------------- | ------------- | ------------------------------------------ |
  | `ML_WG_PORT`           | `51820`       | ホスト `127.0.0.1` の WireGuard UDP ポート |
  | `ML_WG_MTU`            | `1280`        | WireGuard トンネル MTU（Tailscale 整合値） |
  | `ML_TS_PROXY_HOSTNAME` | `ml-infra-gw` | Tailnet 上に表示されるゲートウェイ名       |

> ホスト側の個人 Tailscale で **Exit Node** を有効にしている環境では、個人側 Tailscale が `192.168.200.0/22` の経路より優先される場合があります。繋がらない場合は Exit Node を一時 OFF にして確認してください。

______________________________________________________________________

## Discord チャンネルの使い分け

| チャンネル     | 用途                                                                                     |
| -------------- | ---------------------------------------------------------------------------------------- |
| `#ml-readme`   | 最小限の利用案内（`docs/discord-readme.md` に追従して自動更新・GitHub 詳細ガイドへ誘導） |
| `#ml-status`   | 全ノード稼働状況の常設ボード・コマンド実行（通常テキスト投稿は自動削除）                 |
| `#ml-activity` | VM の起動・予約・停止・破棄の履歴（Bot 専用・メンション通知なし）                        |
| `#ml-general`  | 連絡・相談・雑談・コマンド実行・利用者案内ピン留め                                       |
| Bot からの DM  | 予約からの自動起動完了、期限間近・自動 `shutdown`、`desktop` パスワード                  |

______________________________________________________________________

## よくあるトラブルと対処法

- **`ssh` や `ping` がタイムアウトして `192.168.201.x` に繋がらない**
  1. **方法 A** の場合は、手元の Tailscale アプリが **`ML Infra`** に切り替わっているか確認してください（個人用など別 Tailnet のままだと接続できません）。**方法 B（Docker + WireGuard）** の場合は、`just ts-status` で Tailscale 接続と `wg0` を確認し、ホストの WireGuard トンネルが ON になっているか確認してください（`ping 10.200.200.1` でゲートウェイ到達を確認できます）。
  2. `/status mine` で対象 VM が `running` になっているか確認してください（期限切れで `stopped` になっていれば `/start` で再開できます）。
- **`Permission denied (publickey)` が出る**
  - `/key list` で手元の公開鍵が登録されているか確認し、なければ `/key add` で追加してください。
  - `ssh -i ~/.ssh/id_ed25519 <ユーザー名>@<固定IP>` のように秘密鍵を明示して試してください。
- **DM が届かない**
  - Discord のサーバー設定で **ダイレクトメッセージ受信** を ON にしたうえで、`/status mine` から現在の VM 状態と IP を確認できます。`desktop` パスワードは `/desktop <VM名>` で再発行できます。
- **`/extend` が拒否される**
  - 同じ GPU 枠を待っている予約（キュー）がある場合は延長できません。必要な成果物を `~/nas` へ退避し、期限後に再度 `/start` で予約してください。
- **Windows で `just ts-up` のコンテナが起動しない（改行コード CRLF）**
  - リポジトリの `.gitattributes` で LF を強制し、Docker ビルド時にも CR を自動除去するよう対策済みです。古いチェックアウトで CRLF の警告が出る場合や起動しない場合は、最新へ `git pull` したうえで `git checkout-index --force -- provision/tailscale_proxy/entrypoint.sh` を実行し、`just ts-up` をやり直してください。

______________________________________________________________________

## コマンド早見表

| コマンド                                      | 説明                                                             |
| --------------------------------------------- | ---------------------------------------------------------------- |
| `/register`                                   | 初回登録・Tailscale メールアドレス変更                           |
| `/status [mine \| users \| <ノード名>]`       | クラスタ全体・自分の VM/容量・全ユーザー一覧(管理者)・ノード詳細 |
| `/request <flavor> [duration] [image] [name]` | 新しい GPU VM の作成・起動（満杯時は予約）                       |
| `/shutdown <vm>`                              | VM 停止・GPU 解放（起動予約中なら予約取消）                      |
| `/start <vm> [duration] [flavor]`             | 停止中 VM の再開（満杯時は起動予約）                             |
| `/extend <vm> <duration>`                     | 稼働中 VM の利用期限を延長                                       |
| `/clone <source_vm> [new_name]`               | 停止中 VM の `/` を複製して新 VM を作成                          |
| `/rename <vm> <new_name>`                     | 自分の VM の名称を変更（稼働中・停止中・予約中）                 |
| `/destroy <vm>`                               | VM とローカルディスクを完全破棄（確認ボタンあり）                |
| `/desktop <vm>`                               | `desktop` VM の RDP/Sunshine 一時パスワード再発行                |
| `/key list` / `/key add` / `/key remove`      | SSH 公開鍵の一覧表示・追加・削除                                 |
