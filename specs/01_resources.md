# マシンリソースとネットワーク

最終更新: 2026-12-16 / ステータス: 草案（Proxmox VE オンデマンド VM 方式 v2.2）

## 1. 基本方針

- すべての GPU マシン（シングル GPU 機から 6〜8 枚積みのマルチ GPU 機まで）のホスト OS を **Proxmox VE** に統一する
- **Proxmox 標準の Corosync クラスタは組まず、各物理マシンは独立した単体 Proxmox ノードとして運用し、`ml-gate` が各ノードの API を束ねる**（Quorum 割れの制約をなくし、使わないマルチ GPU 機の電源断や 1 台ずつの追加・保守を他ノードと完全に独立して行えるようにするため）
- 利用者には物理マシンを直接貸し出すのではなく、リクエストされた枠（**Flavor**）と任意のカスタム割り当て（`vcpus`・`ram_gb`）に応じて独立 VM を切り出して貸し出す（GPU 付き Flavor は **PCIe パススルー（VFIO）**、GPU なし Flavor は CPU・メモリのみを割り当て）
- コンシューマ向けマザーボードの 2 枚刺し機（`4060 x2` 機、および `Radeon AI PRO R9700 + RX 9060 XT` 機）は切り分けず 2 枚セットの Flavor として丸ごと 1 つの VM に渡し、サーバー・ワークステーション級のマルチ GPU 機（`4090 x6`、`3070 x8` など）は枚数別の Flavor で切り分けて貸し出す
- GPU を一切使わない CPU・メモリのみの VM（`gpus: {}` の Flavor、`image: default` のみ）も、物理ノードの余剰 CPU・RAM を使って作成・運用できる

## 2. ネットワーク構成

### 2.1 単一セグメント（`192.168.200.0/22`）

機械学習セグメントは RTX1300 の 10G ポート配下に **`192.168.200.0/22`（ネットマスク `255.255.252.0`、ゲートウェイ `192.168.200.1`）の単一 L2 セグメント** として構成する。社内系（`192.168.100.0/23`）とは分離する。

| アドレス範囲 | 用途 | 割り当て方式 |
|---|---|---|
| `192.168.200.1` | デフォルトゲートウェイ兼 DNS（RTX1300） | 固定 |
| `192.168.200.2` 〜 `192.168.200.19` | インフラ機器（`ml-gate` `.200.2`、Samba ゲートウェイ `.200.3`、CI `.200.10`、UGREEN NAS `.200.11` 等） | 固定 |
| `192.168.200.20` 〜 `192.168.200.199` | Proxmox VE 物理ノード群 | 固定（無人インストール時の `answer.toml` で静的設定） |
| `192.168.200.200` 〜 `192.168.200.254` | 新規物理マシンの初回 USB ブート時のみ使う一時 DHCP レンジ | RTX1300 DHCP |
| `192.168.201.1` 〜 `192.168.203.254` | **貸し出し VM 専用の固定 IP プール（計 762 アドレス）** | `ml-gate` が採番し Cloud-Init で設定 |

- **VM の IP 不変性**: `/request`（予約時を含む）または `/clone` の受付時点で未使用の IP を 1 つ割り当て、**新規予約待ち（`create_queued`）・稼働中（`running`）・停止中（`stopped`）・起動予約待ち（`start_queued`）を通じて、`/destroy` で削除されるまで同じ IP を維持する**

### 2.2 外部・社内からの接続（Tailscale Subnet Router ＋ ACL 自動制御）

拠点側にグローバル IP がない環境で SSH・VSCode・RDP・Sunshine（UDP 映像配信）をすべて直通させるため、**ML 専用 Tailnet** を使う（想定利用者 3〜4 人。Tailscale Free プランの 6 ユーザー枠内で運用する）。

- 利用者（社内メンバー・外部研究者）は初回登録時に **ML 専用 Tailnet へメンバー招待** を受ける。個々の貸し出し VM には Tailscale を入れない
- LAN 内の **Subnet Router** が VM 専用帯（`192.168.201.0/24`、`192.168.202.0/24`、`192.168.203.0/24`）だけを Tailnet に広報する。インフラ帯（`192.168.200.0/24`）は一般利用者には公開しない
- `ml-gate` は VM の起動・停止のたびに Tailscale Policy API で ACL を更新し、**「その利用者のメールアドレス → 自分が現在 `running` にしている VM の IP（全 TCP/UDP ポート）」だけを通す**

### 2.3 LAN 内の横通信遮断（Proxmox Firewall）

貸し出し VM 内では利用者に完全な `sudo`（`root`）を渡すため、VM の内側から他人の VM や管理画面・UGREEN NAS 本体へ直接アクセスできないよう、**Proxmox VE ホスト外側の Firewall（VM 側からは解除不可）** で全テナント VM にルールを適用する。同一利用者が所有する稼働中（`running`）の VM 同士のみ、別物理 Proxmox ノードを跨ぐ場合も含めて双方向通信を動的に許可する。

- **許可（OUT）**:
  - `192.168.200.1`（ゲートウェイ・DNS）および `192.168.200.0/22`・`192.168.100.0/23` 外（インターネット）への通信
  - `192.168.200.3`（UGREEN NAS 上で macvlan 専用 IP を持つ `ml-smb` コンテナ）の SMB ポート（`445/tcp`）への通信
  - **同一利用者が現在 `running` にしている他の VM の固定 IP 宛て（全プロトコル・全ポート）**
- **許可（IN）**:
  - `192.168.200.2`（`ml-gate` Subnet Router / Prometheus）および `100.64.0.0/10`（Tailscale CGNAT）からの通信
  - **同一利用者が現在 `running` にしている他の VM の固定 IP からの通信（全プロトコル・全ポート）**
- **遮断（OUT / IN）**:
  - 上記を除く `192.168.200.0/22` および社内系 `192.168.100.0/23` 宛て・発の通信すべて（他人の VM、Proxmox 管理画面 `:8006`、`ml-gate` `.200.2` への VM 発信、UGREEN NAS 本体 `.200.11` の全ポートなどをすべて遮断）
- **動的同期と無瞬断更新**:
  - VM の作成・起動・停止・破棄・期限切れ・ゲスト停止検知のたびに、対象利用者の全 `running` VM が配置された各 Proxmox ノードの Firewall ルールを同期する（新ルール先頭挿入→旧ルール末尾削除の順序により稼働中 VM でもフェイルオープンにならない）。一時的なノード障害で同期できなかった分は 1 分定期処理で自動修復する

## 3. インフラ用マシン・サービス（利用者には直接触らせない）

| IP | 名前 | 役割 |
|---|---|---|
| `192.168.200.2` | `ml-gate` | Raspberry Pi。Discord Bot、CLI（`mlgatectl`）、レジストリ（SQLite）、スケジューラ、Proxmox 無人導入 HTTP エンドポイント、Prometheus / Alertmanager（SD カード保護のため TSDB は USB SSD または `tmpfs` 配置）、Tailscale Subnet Router を担う |
| `192.168.200.3` | `ml-smb` | **UGREEN NAS（`.200.11`）上で稼働する標準 Debian Samba Docker コンテナ**（macvlan で専用 IP `.200.3` を割り当て 10GbE 直結、UGOS 本体の SMB とは完全分離）。NAS ローカルボリュームをバインドマウントし、`ml-gate` からの SSH 制御で利用者別 SMB アカウントを発行して各 VM に `~/nas` と `~/datasets` を配信する。全 GPU マシンを電源断しても常時稼働する |
| `192.168.200.10` | `(CI)` | CI・検証用の Proxmox 環境 |
| `192.168.200.11` | `NAS` | UGREEN DXP4800 Plus。実データの保管（`users` と `datasets` の Btrfs 日次スナップショット有効）、`ml-smb` コンテナのホスト、および `ml-gate` の restic バックアップ保存先 |

## 4. 管理者の遠隔操作（BMC・KVM over IP）

- OS の入れ直し、BIOS 設定、固まった物理ホストの電源操作を遠隔で行うためのもの。**管理者だけが使い、利用者には一切公開しない**
- マルチ GPU サーバーの内蔵 BMC（ASPEED 等）は管理網に置き、Proxmox 自動インストール ISO の Virtual Media マウントにも活用する。BMC の内蔵 VGA はホストコンソール用とし、VFIO パススルー対象から除外する

## 5. 物理ノード・3 階層ストレージ・Flavor の定義

物理マシンの構成（複数ディスク構成を含む）と、利用者が `/request` で選択できるリソース枠（**Flavor**）は git 管理の `machines.yaml` を正本とする。

### 5.1 物理ノードの 3 階層ローカルストレージ

マシンによって単一 SSD 機と複数ディスク機（例: `1TB システム SSD` ＋ `2TB 高速 SSD` ＋ `10TB HDD`）が混在するため、次の 3 階層で統一的に扱う。

| 層 | `machines.yaml` の項目 | Proxmox ストレージ種別 | 役割とゲスト VM からの見え方 |
|---|---|---|---|
| **システム層（必須）** | `install_disk` | ZFS（`local-zfs`） | 無人インストーラが使用する 1 本。Proxmox 本体・VM テンプレート・**各 VM のシステムディスク `/`（`~`・OS・`apt`・Docker）** を置く。`/clone` で複製される対象 |
| **高速データ層（任意）** | `extra_pools.fast` | ZFS（`fast`） | セカンダリの高速 SSD（2TB 等）があるノードで構成。VM に Thin 仮想ディスクとして自動追加し、**ホーム直下の `~/fast`** に直接マウントする |
| **大容量データ層（任意）** | `extra_pools.hdd` | LVM-thin（`hdd`） | 大容量 HDD（10TB 等）があるノードで構成（HDD で RAM を消費しない LVM-thin）。VM に Thin 仮想ディスクとして自動追加し、**ホーム直下の `~/hdd`** に直接マウントする |

- `~/fast` と `~/hdd` は `/shutdown` 中もそのまま保持され、`/destroy` 時に VM 本体と一緒に一括削除される。**`/clone` 時は巨大な一時データのコピーを避けるためシステムディスク（`/`）のみを複製し、`~/fast` と `~/hdd` には新しい空の Thin ボリュームを割り当てる**

### 5.2 `machines.yaml` の定義形式

- 物理ハードウェアの詳細（CPU モデル名・コア数、RAM 容量、各 GPU の具体的な PCI バスアドレス `0000:01:00` 等）は、Proxmox インストール後の自動受け入れ（`10_machine_onboarding.md`）で Proxmox API から自動検出して `nodes.inventory` に記録する。人が `nodes:` に書くのは **`ip`・`mac`・`install_disk`・期待する搭載 GPU 枚数マップ `gpus`**（および任意の `extra_pools`・`allow_flavors`・ノード別 GPU 電力上限上書き `power_limit_watts`・`desktop` イメージ用ディスプレイ GPU 指定 `desktop_display_pci`・表示用 CPU ラベル上書き `cpu_label`）だけでよい（特定の PCI アドレスを明示制限したい場合のみ `pci_devices` を任意指定する）。`cpu_label` 未指定時は自動検出した `inventory.cpu_model` を短縮表示する
- `desktop_display_pci` は、`image: desktop` 時に画面出力・コンポジタ（GNOME Wayland / 仮想ディスプレイ）を担当させる PCI アドレスを宣言する任意項目である。指定先が計算用 `gpus` に含まれない補助 GPU（例: `pve-5070ti-a` の Ryzen 7 8700G iGPU）の場合は `image: default` では渡さず `image: desktop` 時のみ末尾の `hostpci` として追加パススルーする（同一ノードで補助 iGPU を使う `desktop` VM は同時 1 台まで）。指定先が計算用 `gpus` に含まれる場合（例: `pve-4060-dual` の PCIe x4 接続側 4060）は、常に高速な計算側（PCIe x8 側）が先頭（`cuda:0`）・ディスプレイ用側が末尾となる順序でパススルーし、`image: desktop` 時に末尾側をディスプレイ専用に固定する
- 電源容量超過を抑えるため、GPU 電力制限（Power Limit）は基本未設定（制限なし）とし、電源容量が厳しい特別なマルチ GPU サーバー等でのみ `nodes.<node>.power_limit_watts`（必要に応じて `gpu_types.<type>.power_limit_watts`）を追記する（優先順位: ノード個別 > GPU 種別既定）
- RTX 3000 系（Ampere）・RTX 4000 系（Ada Lovelace）の Tensor Core 速度制限解除（`Zagitta/gpu-unlock`）は `gpu_types.<type>.gpu_unlock: true` で宣言し、Proxmox VE ホストの受け入れ時に自動構成する（ゲスト VM テンプレートには組み込まない。RTX 5000 系および AMD は対象外）
- Flavor の `gpus` も同様に `{ <gpu_type>: <枚数> }` のマップで表すことで、「同種 GPU N 枚（`4090-4` 等）」「異種 GPU セット（`radeon-set` = R9700 + 9060XT）」「GPU なし CPU-only（`gpus: {}` の `cpu-4` 等）」を特別扱いなく同一構造で表現する

```yaml
gpu_types:
  rtx-4060:         { vendor: nvidia, vram_gb: 8,  gpu_unlock: true }
  rtx-5070ti:       { vendor: nvidia, vram_gb: 16 }
  rtx-4090:         { vendor: nvidia, vram_gb: 24, gpu_unlock: true }
  rtx-3070:         { vendor: nvidia, vram_gb: 8,  gpu_unlock: true }
  radeon-pro-r9700: { vendor: amd,    vram_gb: 32 }
  rx-9060xt:        { vendor: amd,    vram_gb: 16 }

nodes:
  pve-4060-a:
    ip: 192.168.200.21
    mac: "aa:bb:cc:dd:ee:01"
    install_disk: "/dev/disk/by-id/nvme-..."
    gpus: { rtx-4060: 1 }

  pve-4060-b:
    ip: 192.168.200.22
    mac: "aa:bb:cc:dd:ee:02"
    install_disk: "/dev/disk/by-id/nvme-..."
    gpus: { rtx-4060: 1 }

  pve-4060-dual:
    ip: 192.168.200.23
    mac: "aa:bb:cc:dd:ee:03"
    install_disk: "/dev/disk/by-id/nvme-1tb-..."
    extra_pools:
      fast: { device: "/dev/disk/by-id/nvme-2tb-...", kind: zfs,     vm_quota_gb: 500 }
      hdd:  { device: "/dev/disk/by-id/ata-10tb-...", kind: lvmthin, vm_quota_gb: 2000 }
    allow_flavors: [4060-2, cpu-4, cpu-8, cpu-16]    # GPU は 2 枚セット枠のみ許可（CPU-only 相乗り可）
    gpus: { rtx-4060: 2 }
    desktop_display_pci: "0000:05:00.0"              # PCIe x4 側を desktop 表示用に固定（x8 側を cuda:0 に維持）

  pve-radeon-a:
    ip: 192.168.200.24
    mac: "aa:bb:cc:dd:ee:04"
    install_disk: "/dev/disk/by-id/nvme-..."
    allow_flavors: [radeon-set]                      # 切り分けず R9700 + 9060XT セット枠のみ許可
    gpus: { radeon-pro-r9700: 1, rx-9060xt: 1 }

  pve-5070ti-a:
    ip: 192.168.200.25
    mac: "aa:bb:cc:dd:ee:05"
    install_disk: "/dev/disk/by-id/nvme-..."
    gpus: { rtx-5070ti: 1 }
    desktop_display_pci: "0000:c6:00.0"              # Ryzen 8700G iGPU: desktop 時のみ追加パススルー

  # 今後追加:
  # pve-4090-a (gpus: { rtx-4090: 6 }, power_limit_watts: { rtx-4090: 300 })
  # pve-3070-a (gpus: { rtx-3070: 8 }, power_limit_watts: { rtx-3070: 180 })

flavors:
  4060-1:     { gpus: { rtx-4060: 1 },                       vcpus: 12, ram_gb: 48,  disk_gb: 120 }
  4060-2:     { gpus: { rtx-4060: 2 },                       vcpus: 20, ram_gb: 96,  disk_gb: 150 }
  radeon-set: { gpus: { radeon-pro-r9700: 1, rx-9060xt: 1 }, vcpus: 20, ram_gb: 96,  disk_gb: 150 }
  5070ti-1:   { gpus: { rtx-5070ti: 1 },                     vcpus: 12, ram_gb: 48,  disk_gb: 120 }
  4090-1:     { gpus: { rtx-4090: 1 },                       vcpus: 8,  ram_gb: 64,  disk_gb: 150 }
  4090-2:     { gpus: { rtx-4090: 2 },                       vcpus: 16, ram_gb: 128, disk_gb: 200 }
  4090-4:     { gpus: { rtx-4090: 4 },                       vcpus: 32, ram_gb: 256, disk_gb: 300 }
  4090-6:     { gpus: { rtx-4090: 6 },                       vcpus: 48, ram_gb: 384, disk_gb: 400 }
  3070-1:     { gpus: { rtx-3070: 1 },                       vcpus: 4,  ram_gb: 24,  disk_gb: 100 }
  3070-2:     { gpus: { rtx-3070: 2 },                       vcpus: 8,  ram_gb: 48,  disk_gb: 120 }
  3070-4:     { gpus: { rtx-3070: 4 },                       vcpus: 16, ram_gb: 96,  disk_gb: 180 }
  3070-8:     { gpus: { rtx-3070: 8 },                       vcpus: 32, ram_gb: 192, disk_gb: 300 }
  cpu-4:      { gpus: {},                                    vcpus: 4,  ram_gb: 8,   disk_gb: 120 }
  cpu-8:      { gpus: {},                                    vcpus: 8,  ram_gb: 16,  disk_gb: 120 }
  cpu-16:     { gpus: {},                                    vcpus: 16, ram_gb: 32,  disk_gb: 120 }
```
