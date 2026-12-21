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
   - **方法 B（Docker プロキシ経由）**: ホスト PC の Tailnet を切り替えずに使いたい場合は、Docker コンテナ側だけで `ML Infra` に参加し、SOCKS5 プロキシジャンプ（SSH / VSCode / Web UI）や `--profile desktop`（Sunshine / Moonlight / RDP）で接続できます（手順は [（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B)）。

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
   - **方法 B（任意：ホストの Tailnet を切り替えずに Docker プロキシ経由で接続）**：
     - 個人 Tailnet を繋ぎっぱなしにしたい場合は、[`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使って Docker コンテナ側だけで `ML Infra` に参加し、ローカルプロキシ経由で接続できます。詳しい手順は [（任意）ホストの Tailnet を切り替えずに Docker 経由で接続する](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B) を参照してください。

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

| イメージ  | 用途                         | プリインストール内容                                                   | ホーム直下 NAS マウント    |
| --------- | ---------------------------- | ---------------------------------------------------------------------- | -------------------------- |
| `default` | 通常の機械学習・開発（推奨） | Ubuntu 24.04 + GPU ドライバ (`nvidia-smi` / `amd-smi`) + Docker + `uv` | `~/nas`・`~/datasets` あり |
| `desktop` | GUI・3D・VRChat / Resonite   | `default` + GNOME (Wayland) + RDP + Sunshine                           | `~/nas`・`~/datasets` あり |
| `raw`     | 完全に素の環境から構築したい | 素の Ubuntu 24.04（SSH・QEMU Guest Agent のみ）                        | なし                       |

- **空きがある場合**：数十秒で専用 VM が起動し、**固定 IP（`192.168.201.x`〜`203.x`）** と `ssh` コマンドが返信されます。
- **満杯の場合**：予約待ち（`create_queued`）として登録され、固定 IP が先行確保されます。枠が空き次第、**先着順（FIFO）** で自動起動して DM が届きます。
- 1 人あたり同時に保持できる VM には上限（既定 **5 台**、停止中・予約中を含む。管理者が `/config` で変更可）があります。

______________________________________________________________________

## ステップ 3: VM への接続と開発

**方法 A（Tailscale を `ML Infra` に切替済み）** の状態であれば、割り当てられた固定 IP へ直接接続します。**方法 B（Docker プロキシ経由）** の場合は、[Docker 経由の接続手順](#%E4%BB%BB%E6%84%8F%E3%83%9B%E3%82%B9%E3%83%88%E3%81%AE-tailnet-%E3%82%92%E5%88%87%E3%82%8A%E6%9B%BF%E3%81%88%E3%81%9A%E3%81%AB-docker-%E7%B5%8C%E7%94%B1%E3%81%A7%E6%8E%A5%E7%B6%9A%E3%81%99%E3%82%8B) のとおり `~/.ssh/config` に `ProxyCommand` を設定すれば同じ `ssh` コマンドや VSCode で接続できます（Sunshine / Moonlight・RDP 直結は `--profile desktop` で `127.0.0.1` へ接続）。この固定 IP は `/shutdown` や `/start` を繰り返しても **`/destroy` するまで変わりません**。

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

### 5. 不要になった VM を完全に消す (`/destroy`)

```text
/destroy vm:alice-1
```

- 60 秒間有効な確認ボタンが表示されます。確定すると VM 本体とローカルディスク（`/`・`~/fast`・`~/hdd`）が完全消去され、固定 IP が返却されます（`~/nas` と `~/datasets` は消えません）。
- 1 人 5 台の上限があるため、使い終わった VM はこまめに `/destroy` してください。

### 6. SSH 公開鍵を追加・確認・削除する (`/key`)

```text
/key list
/key add key:"ssh-ed25519 AAAA... alice@new-pc"
/key remove fingerprint_or_id:SHA256:...
```

- `/key add` で追加した鍵は、保有中の稼働中 VM にも自動で反映されます（最大 10 本）。
- ロックアウト防止のため、最後の 1 本は削除できません。

______________________________________________________________________

## （任意）ホストの Tailnet を切り替えずに Docker 経由で接続する

個人用や別組織の Tailnet をホスト PC で繋ぎっぱなしにしたい場合は、リポジトリ直下の [`compose.tailscale-proxy.yaml`](../compose.tailscale-proxy.yaml) を使って **Docker コンテナ側だけで `ML Infra` Tailnet と Subnet Router 配下（`192.168.201.0/24`〜`203.0/24`）へ参加**できます。

- **既定モード（`ts-proxy`）**: 特権不要の userspace モードで SOCKS5 (`127.0.0.1:1055`) / HTTP プロキシ (`127.0.0.1:1056`) を提供します。SSH・VSCode Remote-SSH・Web UI・SSH トンネル経由の RDP にそのまま使えます。
- **デスクトップ転送モード（`--profile desktop` / `ts-desktop`）**: UDP ストリーミングを使う **Sunshine / Moonlight** と **RDP 直結** 向けに、指定した 1 台の `desktop` VM へカーネル空間で TCP / UDP ポートを透過転送します。

> **認証とセキュリティの前提**
>
> - `ml-infra` の Tailscale ACL は `/register` で登録した個人のメールアドレス単位でアクセスを許可しています。コンテナ認証時は **タグ付き Auth Key を使わず**、ログに出る URL から自分のアカウントで **`ML Infra`** Tailnet を選んでログインしてください。
> - 公開ポートはすべて **`127.0.0.1`（ループバックのみ）** に限定されています。`0.0.0.0` に広げると同じ LAN の第三者が自分の権限で `ML Infra` へ接続できる踏み台になるため変更しないでください。

### 1. SSH / VSCode / Web UI / RDP（SSH トンネル）— `ts-proxy`

1. コンテナを起動します（`compose.tailscale-proxy.yaml` 単体でも動作します）。

   ```bash
   docker compose -f compose.tailscale-proxy.yaml up -d
   ```

2. **初回のみ** ログに表示される認証 URL をブラウザで開き、自分のアカウントで **`ML Infra`** Tailnet を選んでログインします。

   ```bash
   docker compose -f compose.tailscale-proxy.yaml logs -f ts-proxy
   ```

   認証情報は Docker ボリューム（`ml-infra-tailscale-proxy-state`）に永続化されるため、次回起動時や PC 再起動後は自動で再接続されます（ログイン完了前は `docker ps` 上で `unhealthy` 表示になりますが正常です）。

3. 手元の `~/.ssh/config` に SOCKS5 経由の `ProxyCommand` を追加します。

   ```sshconfig
   # macOS / Linux (BSD nc / openbsd-netcat)
   Host 192.168.200.* 192.168.201.* 192.168.202.* 192.168.203.*
       ProxyCommand nc -X 5 -x 127.0.0.1:1055 %h %p
   ```

   - Linux で `ncat`（`nmap` 同梱）を使う場合: `ProxyCommand ncat --proxy-type socks5 --proxy 127.0.0.1:1055 %h %p`
   - Windows（Git for Windows）の場合: `ProxyCommand "C:/Program Files/Git/mingw64/bin/connect.exe" -S 127.0.0.1:1055 %h %p`

4. これでホスト PC の Tailnet を切り替えずに、通常どおり SSH や VSCode Remote-SSH が使えます。

   ```bash
   # SSH
   ssh alice@192.168.201.12

   # SSH トンネル経由で RDP 接続したい場合（RDP クライアントで 127.0.0.1:13389 へ接続）
   ssh -N -L 13389:127.0.0.1:3389 alice@192.168.201.12
   ```

   Web UI へアクセスしたい場合は、ブラウザのプロキシ拡張（FoxyProxy 等）で `192.168.200.0/22` を SOCKS5 `127.0.0.1:1055`（または HTTP プロキシ `127.0.0.1:1056`）に向けるか、`curl -x http://127.0.0.1:1056 ...` を利用してください。

### 2. Sunshine / Moonlight（＋RDP 直結）— `--profile desktop`

Sunshine / Moonlight は UDP ストリーミング（`47998–48000`, `48002`, `48010/udp`）を使うため、SOCKS5 プロキシ単体では接続できません。`--profile desktop` を有効にすると、`ts-proxy` の SSH 接続を切らずに `desktop` VM 用の TCP / UDP 透過転送コンテナ（`ts-desktop`）を追加起動できます。

1. 接続先 VM の固定 IP を `ML_DESKTOP_HOST` に指定して起動します。

   ```bash
   # macOS / Linux
   ML_DESKTOP_HOST=192.168.201.12 docker compose -f compose.tailscale-proxy.yaml --profile desktop up -d
   ```

   ```powershell
   # Windows PowerShell
   $env:ML_DESKTOP_HOST = "192.168.201.12"
   docker compose -f compose.tailscale-proxy.yaml --profile desktop up -d
   ```

2. **初回のみ** `ts-desktop` のログに表示される認証 URL から **`ML Infra`** Tailnet へログインします（状態は `ml-infra-tailscale-desktop-state` ボリュームに保存されます）。

   ```bash
   docker compose -f compose.tailscale-proxy.yaml --profile desktop logs -f ts-desktop
   ```

3. 手元のクライアントから **`127.0.0.1`** へ接続します。

   - **Sunshine / Moonlight**: Moonlight アプリでホスト **`127.0.0.1`** を追加します。初回ペアリングはブラウザで `https://127.0.0.1:47990` を開き、DM で届いた一時パスワードでログインして PIN を入力します。
   - **RDP**: `127.0.0.1:3389` へそのまま接続できます（ポートが競合する場合は `ML_RDP_PORT=13389` のように変更できます）。

4. 接続先 VM の切替・終了:

   - 別の VM に切り替えたいときは `ML_DESKTOP_HOST=<別のVM IP>` で同じ `up -d` コマンドを実行してください。`ts-desktop` だけが再作成され、**再ログイン不要かつ `ts-proxy` の SSH / VSCode セッションも維持**されます。

   - 使い終わってローカルの Sunshine / RDP ポートを解放したいときは `ts-desktop` だけ停止できます。

     ```bash
     docker compose -f compose.tailscale-proxy.yaml --profile desktop stop ts-desktop
     ```

### 3. 状態確認・カスタマイズ・リセット

- **接続状態と Subnet Route 受信の確認**:

  ```bash
  docker compose -f compose.tailscale-proxy.yaml exec ts-proxy tailscale --socket=/tmp/tailscaled.sock status
  ```

- **主な環境変数**（必要に応じて上書き可）:

  | 環境変数                 | 既定値             | 用途                                       |
  | ------------------------ | ------------------ | ------------------------------------------ |
  | `ML_TS_SOCKS5_PORT`      | `1055`             | ホスト `127.0.0.1` の SOCKS5 ポート        |
  | `ML_TS_HTTP_PROXY_PORT`  | `1056`             | ホスト `127.0.0.1` の HTTP プロキシポート  |
  | `ML_TS_PROXY_HOSTNAME`   | `ml-infra-proxy`   | Tailnet 上に表示される `ts-proxy` ノード名 |
  | `ML_DESKTOP_HOST`        | （必須・既定なし） | `ts-desktop` の転送先 VM IP                |
  | `ML_RDP_PORT`            | `3389`             | ホスト `127.0.0.1` の RDP 転送ポート       |
  | `ML_TS_DESKTOP_HOSTNAME` | `ml-infra-desktop` | Tailnet 上に表示される `ts-desktop` 名     |

- **停止・認証リセット**:

  ```bash
  # 停止（認証状態は保持）
  docker compose -f compose.tailscale-proxy.yaml --profile desktop down

  # 認証状態を消して最初からやり直す場合
  docker compose -f compose.tailscale-proxy.yaml --profile desktop down -v
  ```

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

- **`ssh` がタイムアウトして `192.168.201.x` に繋がらない**
  1. 手元の Tailscale アプリが **`ML Infra`** に切り替わっているか確認してください（個人用など別 Tailnet のままだと接続できません。Tailscale メニューから Switch で **`ML Infra`** を選択してください）。Docker プロキシ経由（方法 B）を使っている場合は、`ts-proxy` コンテナが起動・認証済みであることと `~/.ssh/config` の `ProxyCommand` を確認してください。
  2. `/status mine` で対象 VM が `running` になっているか確認してください（期限切れで `stopped` になっていれば `/start` で再開できます）。
- **`Permission denied (publickey)` が出る**
  - `/key list` で手元の公開鍵が登録されているか確認し、なければ `/key add` で追加してください。
  - `ssh -i ~/.ssh/id_ed25519 <ユーザー名>@<固定IP>` のように秘密鍵を明示して試してください。
- **DM が届かない**
  - Discord のサーバー設定で **ダイレクトメッセージ受信** を ON にしたうえで、`/status mine` から現在の VM 状態と IP を確認できます。`desktop` パスワードは `/desktop <VM名>` で再発行できます。
- **`/extend` が拒否される**
  - 同じ GPU 枠を待っている予約（キュー）がある場合は延長できません。必要な成果物を `~/nas` へ退避し、期限後に再度 `/start` で予約してください。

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
| `/destroy <vm>`                               | VM とローカルディスクを完全破棄（確認ボタンあり）                |
| `/desktop <vm>`                               | `desktop` VM の RDP/Sunshine 一時パスワード再発行                |
| `/key list` / `/key add` / `/key remove`      | SSH 公開鍵の一覧表示・追加・削除                                 |
