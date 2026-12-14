# マシンリソース

最終更新: 2026-12-12 / ステータス: 草案（ML マシンの実機情報はまだ集めていない）

## ネットワークの前提

- 機械学習系のセグメントは `192.168.200.0/24`（RTX1300 の 10G ポートを使う）。社内系の `192.168.100.0/23` とは分ける
- **外部からのアクセスには Tailscale の共有機能（link-based node sharing）を使い、マシンを1台ずつ共有する**。サブネットルーターを使う案は採用しない
  - 共有するマシンは、**タグを付けずに管理者ユーザーの所有**として tailnet に参加させる（タグ付きのマシンは共有できないため）
  - そのため、**キーの期限切れを無効にしておく**
  - 共有先では quarantine（隔離）状態になるので、ML マシンの側から利用者の tailnet へは接続できない
  - 利用者は `100.x.y.z` か `<host>.<tailnet>.ts.net` で接続する
- マシン同士や NAS との通信は LAN（192.168.200.*）を通す
- ※ Tailscale の「タグ」と、下で定義するマシンの「グループタグ」は別のもの。グループタグは本システムの中だけで使う

## インフラ用マシン（利用者には共有しない）

| IP | 名前 | 役割 | Tailscale |
|---|---|---|---|
| 192.168.200.2 | ml-gates | Raspberry Pi。Discord Bot、レジストリ、定期処理、Prometheus を受け持つ。各 ML マシンには、日常の操作で `mlgate` アカウントに、構成管理と受け入れで `admin` アカウントに SSH で接続する | 管理者のアクセス用だけ |
| 192.168.200.10 | (CI) | Proxmox。CI 専用で、利用者には共有しない | - |
| 192.168.200.11 | NAS | UGREEN DXP4800 Plus。全 ML マシンから NFS でマウントする | - |

## 管理者の遠隔操作（BMC・KVM over IP）

- OS の入れ直し、BIOS の設定、固まったマシンの電源の入れ直しを、現地に行かずに行うためのもの。**管理者だけが使い、利用者には共有しない**
- Threadripper（WRX90 と一部の TRX50）や EPYC のサーバー向けマザーボードは、BMC（ASPEED AST2600 など）を積んでいて、Web 画面からの遠隔 KVM・仮想メディア・電源操作ができる。これらには外付けの KVM は要らない
- 今は、BMC を積んだマルチ GPU の重要なサーバーだけを、マシンごとに個別に設定する（BMC の LAN の配線と IP、管理者のアカウント）。BMC のないマシンには、何も付けない（外付けの KVM over IP は、必要になったときに考える）
- BMC と KVM の管理用 LAN は、利用者の届かない場所に置く（Tailscale で共有しない。管理者は ml-gates を踏み台にするか、管理者の tailnet から入る）。ファームウェアの脆弱性が多い機器なので、外から直接届く場所には置かない
- BMC の内蔵 VGA（ASPEED）も OS からは画面の出力先として見える。`remote-desktop` のマシンで GNOME が ASPEED を使ってしまわないかは、実機で確かめる（調査事項 #12）

## ML マシン（利用者に共有する）

| IP | hostname | OS | CPU / コア数 | RAM | GPU（種類 × 枚数） | ローカルディスク | NIC | タグ | 備考 |
|---|---|---|---|---|---|---|---|---|---|
| 192.168.200.? | | Debian | | | | | | | |

※ 計画中のもの: RTX 4090 を積んだ既存マシン群（統合の計画あり）、RTX 3070 ×8 のサーバー（mujou 用）、RTX 4070 Ti ×8 のサーバー（予定）

### 収集方法

ml-gates 上で `inventory_probe.py` を実行し、出力された JSON をもとに上の表を埋める。

```
python3 inventory_probe.py 192.168.200.20 192.168.200.21 ... > inventory.json
```

集める項目: hostname / OS / カーネル / CPU / コア数 / RAM / PCI 上の GPU / nvidia-smi・rocm-smi の出力 / ディスク（SSD か HDD か）/ NIC のリンク速度

## マシン定義（構成管理と Bot が読む宣言）

ハードウェアの詳細は自動で集める。人が書くのは次の項目だけにする。このファイルが、マシンとタグの情報の正本になる（git で管理する）。ここに1件足すと、ml-gates が受け入れの処理を自動で始める（`10_machine_onboarding.md`）。

```yaml
machines:
  gpu-4090-a:
    ip: 192.168.200.20
    os: debian          # debian | ubuntu | arch | fedora
    gpu: nvidia         # nvidia | amd | none
    gpus: 4             # GPU の枚数
    shared: true        # 利用者に共有するか
    tags: [remote-desktop]
    display: nvidia     # remote-desktop のときだけ。nvidia（既定）| igpu（画面は CPU 内蔵の GPU、NVIDIA は計算だけ）
    # storage:          # 任意。省略時は OS ディスクの /home のみ使用
    #   home:           # 任意。/home を載せるサブ SSD
    #     device: /dev/disk/by-id/<sub-ssd-id>
    #     fstype: ext4  # ext4（既定）| xfs | btrfs
    #   volumes:        # 任意。利用者ごとに ~/<name> としてリンクする追加ディスク
    #     - name: archive
    #       device: /dev/disk/by-id/<hdd-id>
    #       mountpoint: /mnt/archive  # 省略時は /mnt/<name>
    #       fstype: ext4
```

### マシン固有ストレージ（`storage:`、任意）

マシンによって「サブ SSD に `/home` を置く」「大容量 HDD に利用者ごとの領域を作り `~/archive` のように見せる」構成を取りたい場合だけ `storage:` を書く。省略したマシンは OS ディスク上の `/home/<user>` をそのまま使う。

- `storage.home`（任意）: `/home` 全体を載せるセカンダリディスク
  - `device`: `/dev/` で始まるブロックデバイス（`/dev/sdb`、`/dev/nvme0n1p1`、`/dev/disk/by-id/...` など。`..` セグメントは不可）
  - `fstype`: `ext4`（既定）、`xfs`、`btrfs` のいずれか
- `storage.volumes`（任意）: 利用者ごとの作業・アーカイブ領域としてマウントする追加ディスクの一覧
  - `name`: `^[a-z0-9][a-z0-9_-]{0,31}$`（`all`・`lost+found`・`nas`・`datasets`・ドット始まりの名前は禁止。`nas` と `datasets` は、NAS が有効な全マシンで自動作成される `~/nas`・`~/datasets` と衝突しないよう予約語とする）。各利用者の `/home/<user>/<name>` が `<mountpoint>/users/<user>` へのシンボリックリンクになる
  - `device`: ブロックデバイスパス（`home` や他の `volumes` と重複不可）
  - `mountpoint`: マウント先ディレクトリ（省略時は `/mnt/<name>`。`/`、`/home`、`/boot`、`/etc`、`/nas`、`/nas-admin` などのシステム領域およびその配下は禁止）
  - `fstype`: `ext4`（既定）、`xfs`、`btrfs` のいずれか
- `/etc/mlgate/storage.json` は、`managed_local: false` の共有 NAS リンク（`nas` → `/nas/users/{user}`、`datasets` → `/nas/datasets`）と、`managed_local: true` のマシン固有 `storage.volumes`（`<mountpoint>/users/{user}`）を統一形式で保持する（バックエンドのマウント管理と `/wipe` 時の削除有無は別々に扱う）。
- 受け入れ時（`10_machine_onboarding.md`）に OS バックエンドデバイスの誤フォーマット防止・`blkid` による冪等フォーマット・UUID 指定の `/etc/fstab` 永続化・`/home` の既存データ移行を行い、Prometheus の `DiskUsageHigh` アラート（`alerts/mlgate.rules.yml`）は `/|/home|/mnt/.*` を監視対象にする。

## グループタグ

マシンをまとめて扱うためのラベル。1台に複数のタグを付けられる。

### 自動で付くタグ

| 元にする項目 | 付くタグ |
|---|---|
| `gpu` | `nvidia` / `amd` / `cpu-only` |
| `gpus` | 2枚以上なら `multigpu` |
| `os` | `debian` / `ubuntu` / `arch` / `fedora` |

### 手で付けるタグ

- `tags:` に書く。例: `remote-desktop`、`large-vram`、`mujou`
- 名前の規則: `^[a-z0-9][a-z0-9-]{0,31}$`。`all` は予約語。マシン名と同じ名前は使えない
- 自動で付くタグと同じ名前を手で書いてもエラーにはならない（重複は無視する）

### タグの使い道

| 使う場所 | 内容 |
|---|---|
| 構成管理 | タグごとに入れるものを決める。`nvidia` → NVIDIA ドライバと nvidia-container-toolkit、`amd` → ROCm、`remote-desktop` → リモートデスクトップ一式（`11_remote_desktop.md`） |
| コマンドの対象指定 | `machine(s)` を受け付けるコマンドすべてで、`tag:<タグ>` と書ける（下の「対象の指定方法」を参照） |
| `/package` | パッケージを入れる対象にできる。あとからタグが付いたマシンにも自動で入る（`03_package_spec.md`） |
| `/config` | マシン単位の設定値を、タグごとに上書きできる（`02_user_management_spec.md` §10） |
| `/status` | タグで絞り込める。一覧にもタグを表示する |

### 対象の指定方法（全コマンド共通）

| 書き方 | 意味 |
|---|---|
| `gpu-4090-a` | そのマシン |
| `tag:nvidia` | `nvidia` タグの付いたマシン全部 |
| `tag:nvidia+multigpu` | 両方のタグが付いたマシン（AND） |
| `all` | 共有している全マシン |
| `a, tag:amd` | カンマで区切ると和集合になる |

- タグを書くと、そのタグが付いたマシン全部に展開してから、マシンごとに処理する
- `/request` の `tag:` も「該当するマシン全部」を占有・予約する意味になる（「空いている1台だけ取る」指定は今は作らない）

## 管理用の git リポジトリ

マシン定義・タグ・基本パッケージは、1つの git リポジトリで管理する。ml-gates はこのリポジトリを読み取り専用で取り込み、5分ごとに変更を確認する。

```
ml-infra/
├── machines.yaml          # マシン定義とタグ（上の「マシン定義」）
├── packages/base.yaml     # 基本パッケージ（03_package_spec.md §2）
├── alerts/                # Prometheus のアラートルール（04_status_spec.md §7）
└── provision/             # 構成管理（ドライバ、リポジトリ追加、各種設定）
```

- 変更を見つけたら、ml-gates は `machines` テーブルを更新し、パッケージと設定値をマシンごとに計算し直して配る
- 反映結果（何が変わり、どのマシンで成功・失敗したか）は管理者チャンネルに投稿する
- 定義に誤りがあるとき（YAML の形式違反、存在しないパッケージ、タグ名の規則違反など）は反映せず、管理者チャンネルに理由を投稿する
