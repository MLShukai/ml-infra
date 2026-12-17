# 既存ソフトと基本ツールの使い分け（v2.2）

最終更新: 2026-12-16
関連: `01_resources.md`、`02_user_management_spec.md`、`03_vm_templates.md`、`10_machine_onboarding.md`

---

## 1. 結論

- **各物理マシンは独立した単体 Proxmox VE ノードとして立て、Corosync クラスタは組まずに `ml-gate` が API で統合管理する**
- **機器導入は Proxmox 公式の自動インストーラ（`--fetch-from http`）＋ 共通 USB 1 本に統一し、現場の手作業をなくす**
- **NAS 配信は UGREEN NAS 上で標準 Debian の Samba Docker コンテナ（`ml-smb`、macvlan 10GbE 直結）を 1 つ動かして担い、UGOS 本体への依存を排除する**

## 2. 他の構成を採用しない理由

| 比較対象 | 採用しない理由 |
|---|---|
| **Proxmox 標準クラスタ（Corosync / pmxcfs）** | 過半数のノードが稼働していないと Quorum を失って残りのノードでも VM 操作ができなくなる。別マシンへのライブ／オフライン移動を行わない本システムでは単体ノード群にする方が、使わないマルチ GPU 機の電源断や 1 台ずつの段階導入が圧倒的に安全で自由になる |
| **UGREEN NAS（UGOS Pro）本体での直接 SMB ユーザー自動生成** | NAS 独自 OS のユーザー管理に依存するとファームウェア更新で壊れやすい。UGREEN 上の Docker で標準 Debian の Samba コンテナ（`ml-smb`）を動かしてボリュームをバインドマウントすれば、全 GPU ノードを電源断しても動き、かつ 10GbE フルスピードと標準 Debian の堅牢さを両立できる |
| **物理マシン相乗り（旧 v1）・Slurm・Incus 単体・OpenStack** | マルチ GPU 切り分け、完全な `sudo`、Wayland ＋ Sunshine リモートデスクトップ、数台規模での保守性のバランスにおいて、単体 Proxmox VE（KVM + VFIO + ZFS/LVM-thin）＋ `ml-gate` が最もシンプルに要件を満たす |

## 3. 採用する基本ツールと役割分担

| 必要な機能 | 使うツール | 役割 |
|---|---|---|
| 物理マシン無人導入 | **`proxmox-auto-install-assistant`（`--fetch-from http`）** | 共通 USB 1 本から起動し、`ml-gate` が MAC アドレスを見て静的 IP・`install_disk`・SSH 鍵入りの `answer.toml` を返す |
| 仮想化と GPU 切り分け | **単体 Proxmox VE（KVM + VFIO PCIe パススルー）** | 指定 Flavor の GPU を VM に直接渡し、完全な `sudo` とネイティブ同等の GPU・デスクトップ性能を提供する |
| 3 階層ローカルストレージ | **ZFS（システム `local-zfs`・高速 `fast`）＋ LVM-thin（大容量 `hdd`）** | SSD では Linked Clone / Full Clone と圧縮が効く ZFS を使い、大容量 HDD では RAM を圧迫しない LVM-thin を使って Thin 仮想ディスクを切り出す |
| ゲスト初期設定とホーム直下マウント | **Cloud-Init ＋ QEMU Guest Agent** | 固定 IP（`192.168.201〜203.*`）、アカウント、SSH 鍵、および `~/fast`・`~/hdd`・`~/nas`・`~/datasets` のホーム直下マウントを構成する |
| ネットワーク隔離 | **Tailscale（Subnet Router ＋ ACL API）＋ Proxmox Firewall** | 外部からの直通アクセス（SSH・RDP・Sunshine UDP）と、他人の VM・管理網・UGREEN 本体へのアクセス遮断を担う |
| 共有データセットと個人永続領域 | **`ml-smb`（UGREEN 上の Debian Samba コンテナ）＋ Btrfs スナップショット** | ローカルボリューム直結の 10GbE 配信、利用者別 SMB 認証と Sticky Bit による誤削除防止、スナップショット保護を担う |
| 監視・アラート・バックアップ | **node_exporter ＋ Prometheus ＋ Alertmanager ／ restic** | ノード死活・全ストレージプール容量・GPU 温度・バックアップ鮮度の監視と、2 拠点暗号化バックアップを担う |
