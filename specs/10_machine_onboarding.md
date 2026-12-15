# マシンの受け入れと取り外し（叩き台 v0.2）

最終更新: 2026-12-13
関連: `01_resources.md`（マシン定義・タグ）／ `02_user_management_spec.md`（`mlgate`、sshd）／ `03_package_spec.md`（パッケージ）／ `04_status_spec.md`（監視）

---

## 1. 方針

- 人がやるのは「OS を入れて SSH でつなげる状態にする」ことと「git のマシン定義に1件足す」ことだけにする。そこから先（ソフトの導入、NAS、監視、Tailscale、動作確認、公開）は ml-gates が自動で行う
- 受け入れの処理は何度やり直しても同じ結果になるようにする（途中で失敗しても、もう一度流せば続きから終わる）
- 本番の受け入れと、試験環境（`07_test_environment.md`）の VM の構成は、同じ構成管理のコードで行う

## 2. 前提（人が用意する状態）

| 項目 | 内容 |
|---|---|
| OS | Debian / Ubuntu / Arch / Fedora のいずれか（v1 で自動化に対応するのは Debian だけ。§6） |
| ネットワーク | 192.168.200.0/24 につながり、IP が固定されている（RTX1300 で MAC アドレスに IP を割り当てる） |
| SSH | sshd が動いている |
| 管理用アカウント | ユーザー名 `gop`。ml-gates の SSH 公開鍵が `~gop/.ssh/authorized_keys` に入っている。パスワードなしで sudo できる |

- 管理用アカウントの名前は、`ml-infra` の設定 `admin_user`（既定 `gop`）に1か所だけ書く。受け入れと構成管理のコードは、名前を直接書かずにここから読む
- すでに `gop` で動いているマシン（CI マシンなど）を受け入れるときは、ml-gates の公開鍵と NOPASSWD の sudoers を足してから `machines.yaml` に載せる

## 3. 受け入れの流れ

### 3.1 人がやること

1. 上の前提の状態にする（OS のインストールは Ventoy の USB で行う。設定テンプレートと手順は `provision/ventoy/` と `docs/os-install.md` を参照）
2. `ml-infra/machines.yaml` に1件足して git に取り込む

```yaml
  gpu-4070ti-a:
    ip: 192.168.200.30
    os: debian
    gpu: nvidia
    gpus: 8
    shared: true
    tags: [mujou]
```

3. `#ml-admin` に Tailscale のログイン用 URL が届いたら、開いて管理者アカウントでログインする（§3.3 の手順 8）

### 3.2 ml-gates が自動でやること

ml-gates は git の変更（5分ごとに確認）で新しいマシンを見つけると、`machines` テーブルに `state = onboarding` で登録し、下の手順を順に行う。各手順が終わるたびに `onboard_step` を記録する。進み具合は `#ml-admin` の1つの投稿を書き換えて見せる。

| # | 手順 | 内容 | 失敗したとき |
|---|---|---|---|
| 1 | 接続の確認 | `gop@<ip>`（`admin_user`）に SSH でつなぎ、`sudo -n true` が通ることを確かめる | 中止して `#ml-admin` に理由を出す |
| 2 | OS の確認 | `/etc/os-release` を読み、マシン定義の `os` と一致するか、対応している OS とバージョンかを確かめる | 中止する |
| 3 | ハードウェアの確認 | CPU、メモリ、ディスク、NIC、PCI 上の GPU を集めて `inventory` に保存する。マシン定義の `gpu` と `gpus` と食い違えば知らせる | 食い違いは警告だけ（管理者が定義を直すか、そのまま進める） |
| 4 | 基本の設定 | ホスト名（マシン定義の名前）、タイムゾーン、NTP（systemd-timesyncd）、apt のリポジトリ（Debian の non-free-firmware を含む） | 中止する |
| 4b | ストレージ構成（`storage:` がある場合） | `storage.home`（`/home` 用サブ SSD）と `storage.volumes`（追加ボリューム）を安全ガード付きでフォーマット・UUID マウントし、`/etc/mlgate/storage.json` を書き出す（下の「ストレージ構成の安全ガード」） | 中止する |
| 5 | GPU ドライバ | `nvidia` タグ: NVIDIA 公式の apt リポジトリから、ドライバの系列を固定して入れる（§5.1）。`amd` タグ: ROCm。入れたあとに再起動し、戻ってくるのを待って `nvidia-smi` / `rocm-smi` が動くことを確かめる | 中止する |
| 6 | ソフトの導入 | 基本パッケージ（`base.yaml` の `all` とタグの分）、Docker Engine（公式リポジトリ。データの置き場はローカルディスク）、nvidia-container-toolkit（`nvidia` タグのとき）、`prometheus-node-exporter`（textfile collector を有効にする）、`nfs-common`、auditd（docker の操作の記録。提案） | 中止する |
| 7 | 管理システムの部品 | グループ `mlusers`、`mlgate` アカウント（forced command と sudoers）、`/usr/local/sbin/mlgate`、利用者の sudoers（`02` §8.4）、`mlgate-keys`、`mlgate-tick.timer`、`/etc/mlgate/`（admins、空の state.json、`storage.json` 同期）、sshd の設定（`sshd -t` で検証してから再読み込み）、NAS の `/nas` マウント（systemd の automount） | 中止する。sshd の設定が不正なら、元に戻してから中止する |
| 8 | Tailscale | Tailscale を入れて `tailscale up --hostname=<名前>` を実行し、表示されたログイン用 URL を `#ml-admin` に投稿する。管理者がログインするまで待つ（タグは付けない）。ログインできたら、API でキーの期限切れを無効にし、デバイス ID を `machines.ts_device_id` に保存する | 24時間待ってもログインされなければ、`#ml-admin` に再通知する |
| 9 | 動作確認 | 下の §3.4 の確認を流す | 中止する |
| 10 | 公開 | `state = active` にする。Prometheus の収集先に加える（ml-gates がマシン一覧から収集先のファイルを作り直す）。`shared: true` なら `/request` の対象にする。`#ml-admin` に完了を、`#ml-activity` に「新しいマシンが使えるようになった」を投稿する | — |

- 途中で止まったときは、管理者が原因を直してから `mlgatectl machine onboard <名前>` で再実行する。済んだ手順も含めて最初から流すが、どの手順も冪等なので、終わっているものは何もせずに通過する
- 手順 4〜7 は構成管理（pyinfra）のコードで、本番でも試験環境でも同じものを使う

#### ストレージ構成の安全ガード（`storage` デプロイ）

`machines.yaml` に `storage:` が書かれているマシンでは、手順 4（`base`）の直後・`docker` / `mlgate` の前に `storage` デプロイが実行される。また、手順 7 の `mlgate` デプロイでも受け入れ時は `/etc/mlgate/storage.json` を同期するため、`storage:` を書かないマシンであっても `nas_export` が設定されていれば `nas`・`datasets` エントリが自動で書き出される（`storage:` も `nas_export` もない場合は `{"volumes": []}`）。一方、`mlgate` エージェントの自己更新（`deploy_agent`）では既存の `/etc/mlgate/storage.json` を上書きしない。

1. **OS バックエンドデバイスの保護**: `readlink -f` で対象デバイスを解決し、`findmnt -n -o SOURCE /`・`/boot`・`/boot/efi` および `swapon --show=NAME --noheadings` と `lsblk`（親ディスク／ホルダー／PKNAME）を走査して、OS ルート・ブート・EFI・スワップと共有するデバイスへのフォーマット／マウントを拒否して異常終了する。
2. **`blkid` による冪等フォーマットと UUID `/etc/fstab`**: `blkid -o value -s TYPE` で既存ファイルシステムを確認し、空の場合のみ `mkfs.<fstype>`（`ext4` / `xfs` / `btrfs`。必要に応じ `xfsprogs` / `btrfs-progs` を導入）を実行する。異なるファイルシステムが既にある場合は破壊せず異常終了する。その後 `blkid -o value -s UUID` で UUID を取得し、`/etc/fstab` に `UUID=<uuid> <mountpoint> <fstype> defaults,nofail 0 2` を重複なく登録する。
3. **`/home` サブ SSD 移行ガード（`storage.home` 指定時）**: `findmnt -n -o UUID /home` が対象と異なる別 UUID であれば二重マウントを避けて異常終了する。未マウントの場合はエラー時に必ずアンマウントする `trap` 付きで一時ディレクトリ `/run/mlgate-home-stage` にマウントし、既存の `/home/.`（`admin_user` の `.ssh/authorized_keys` を含む）を所有者・権限ごとコピーしてから `/etc/fstab` 更新と `mount /home` を行い、`mountpoint -q /home` および `/home/<admin_user>/.ssh/authorized_keys` の存在を検証する。
4. **追加ボリューム（`storage.volumes`）および統一 `/etc/mlgate/storage.json` の書き出し**: `storage.volumes` の各エントリについて `<mountpoint>` をマウントし、`<mountpoint>/users`（`root:root` `0755`）を作成したうえで、`/etc/mlgate/storage.json` を原子的に書き出す。`nas_export` が有効なマシンでは `{"name": "nas", "target": "/nas/users/{user}", "managed_local": false}` と `{"name": "datasets", "target": "/nas/datasets", "managed_local": false}` を含め、`storage.volumes` は `{"name": "<name>", "target": "<mountpoint>/users/{user}", "managed_local": true}` として並べる。

### 3.3 Tailscale の登録を手作業のログインにする理由

- マシンを利用者に共有するには、タグを付けずに管理者ユーザーの持ち物として登録する必要がある
- API（OAuth クライアント）で作る登録用の鍵（auth key）には、必ずタグを付けなければならない。タグ付きのマシンは共有できないので、この方法は使えない
- 管理者が管理画面で作るタグなしの登録用の鍵なら使えるが、最長 90 日で期限が切れ、長く保管しておくと漏れたときの危険が残る
- マシンの受け入れはまれなので、ログイン用 URL を 1 回クリックしてもらう方式にする（保管する秘密情報が増えない）

### 3.4 動作確認

| 確認 | 内容 |
|---|---|
| GPU | `nvidia-smi` / `rocm-smi` で、マシン定義どおりの枚数が見える |
| Docker | `docker run --rm hello-world` が動く。`nvidia` タグなら、GPU を渡したコンテナから GPU が見える |
| NAS | `/nas` がマウントでき、`/nas/datasets` が読める |
| 監視 | ml-gates から node_exporter に届き、`mlgate.prom` が出ている |
| アクセス制御 | 登録されていないユーザーの鍵を `mlgate-keys` が返さない。`gop` は今まで通りログインできる |
| 占有 | 試験用のユーザーで `mlgate request` と `release` が通り、イベントが出る（試験用のユーザーは確認後に消す） |
| ストレージ（`storage.json` / `storage:`） | `storage:` 定義時は `/home` や `/mnt/<name>` が `UUID=` で `/etc/fstab` に載りマウントされていること。`/etc/mlgate/storage.json` が統一スキーマ（`target`・`managed_local`、NAS 有効時は `nas` / `datasets` を含む）と一致すること |
| Tailscale | tailnet に参加していて、キーの期限切れが無効になっている |

## 4. 取り外し

1. 管理者が `machines.yaml` からそのマシンを消す（または `state: retire` を書く）
2. ml-gates は `state = retiring` にして、新しい `/request` を受け付けなくする。占有者と予約者には DM で知らせる
3. 占有が終わるのを待つか、管理者が `/release` で外す
4. ml-gates が後片付けをする: 利用者アカウントの削除（`mlgate wipe` を全員分）、Tailscale の招待の削除（共有の取り消しは `02` §11 の手順）、Tailscale からデバイスを削除、Prometheus の収集先から外す
5. `state = retired` にして、`#ml-admin` と `#ml-activity` に知らせる

- ディスクの消去や OS の入れ直しは、管理者が手作業で行う

## 5. 構成管理の作り

- pyinfra で書き、手順ごとに「デプロイ」を分ける（`base`、`storage`、`gpu_nvidia`、`gpu_amd`、`docker`、`mlgate`、`nas`、`monitoring`、`tailscale`、`remote_desktop`。`storage` は `storage:` 定義があるマシンだけ、`remote_desktop` は `remote-desktop` タグのマシンだけ。`11_remote_desktop.md`）
- ml-gates は管理用アカウント（`gop`）で SSH して流す。日常の操作（占有、アカウント作成）は `mlgate` アカウントで行い、`gop` は使わない
- 基本パッケージの同期（`03_package_spec.md`）も、このデプロイの一部として流せるようにする

### 5.1 NVIDIA ドライバ

- Debian の標準パッケージではなく、NVIDIA 公式の apt リポジトリ（CUDA リポジトリ）を使う。Debian 13 の標準パッケージのドライバは 550 系で、CUDA 13 のコンテナが動かない（CUDA 13 には 580 系以上が要る）。GeForce では、古いドライバで新しい CUDA を動かす仕組み（forward compatibility）も使えない
- 計算用の構成だけを入れる: `nvidia-driver-cuda nvidia-kernel-open-dkms`（open カーネルモジュール。公式ではこれだけになった。Turing 以降の GPU に対応）。ホストに CUDA Toolkit は入れない（コンテナが持ってくる）。`remote-desktop` タグがあり、`display: nvidia`（既定）のマシンだけは、画面の描画に要る部品も含む `nvidia-driver` を入れる。`display: igpu` のマシンは計算用だけのままにする（`11_remote_desktop.md` §4.1）
- 系列は `nvidia-driver-pinning-<系列>` で固定する。使う系列は git の `ml-infra` に1か所だけ書く（例: `nvidia_driver_branch: 580`）
- ドライバのパッケージは自動更新（unattended-upgrades）から外す。ドライバの本体だけが更新されて再起動していないと、カーネル側と食い違って GPU が使えなくなるため
- 系列を上げるときは、git の系列を書き換えたあと、マシンが空いているときに `/maintenance` を入れてから `mlgatectl machine driver-upgrade <selector>` で1台ずつ更新して再起動する。まず1台で新しい CUDA のコンテナが動くことを確かめてから残りに広げる
- カーネルはセキュリティ更新として自動で入れる。DKMS が新しいカーネル用のモジュールを作り、再起動は誰も使っていないときに `mlgate tick` が行う（`02` §8.6）

## 6. OS ごとの対応

| OS | v1 での扱い | 主な違い |
|---|---|---|
| Debian | 自動化に対応する | apt、non-free の NVIDIA ドライバ、Docker と ROCm の公式リポジトリ |
| Ubuntu | 未対応（手順 2 で止める） | apt。ドライバは ubuntu-drivers |
| Fedora | 未対応 | dnf。NVIDIA は RPM Fusion |
| Arch | 未対応 | pacman |

- デプロイの中で OS ごとに分岐する部分は、パッケージ名、リポジトリの追加、ドライバの入れ方に限る。それ以外（`mlgate`、sshd の設定、監視）は共通にする
- 対応する OS を増やすときは、試験環境で OS ごとのテンプレートを用意し、受け入れの試験シナリオを流してから有効にする

## 7. 未決事項

- Tailscale のキーの期限切れを無効にする API に、どの権限（OAuth のスコープ）が必要か（調査事項 #2 に含める）。API で無効にできない場合は、ログインのついでに管理画面で無効にしてもらう
- 最初に固定するドライバの系列（580 か、それより新しい系列か）
