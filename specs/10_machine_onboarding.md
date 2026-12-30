# Proxmox ノードの無人導入・受け入れ・取り外し（v2.2 叩き台）

最終更新: 2026-12-16
関連: `01_resources.md`（単体ノード構成・3 階層ストレージ）／ `02_user_management_spec.md`（ノード状態）／ `03_vm_templates.md`（VM テンプレート）

---

## 1. 方針

- **機器ごとの現場作業を極限までなくす**: Proxmox 公式の `proxmox-auto-install-assistant --fetch-from http` を使い、**全マシン共通の USB メモリ 1 本（焼き直し不要。BMC 付きサーバー機なら Virtual Media マウントのみ）** で無人インストールできるようにする
- モニター・キーボードでのホスト名入力やパーティション対話選択、RTX1300 での MAC 固定 DHCP 登録はすべて不要にする
- インストール完了後の初回起動から、VFIO 設定・3 階層ストレージプール（`fast` / `hdd`）構築・Firewall 設定・VM テンプレート作成・公開までを `ml-gate` が一貫して自動実行する

## 2. 共通インストール USB の準備（最初に 1 回だけ）

`ml-gate` の自動インストールエンドポイント URL だけを埋め込んだ Proxmox VE 自動インストール ISO を 1 つ生成し、USB メモリに書き込む。

```bash
proxmox-auto-install-assistant prepare-iso proxmox-ve.iso \
  --fetch-from http \
  --url "http://192.168.200.2:8880/pve-install" \
  --output proxmox-ve-mlgate-auto.iso
```

- この ISO 自体にはパスワードハッシュ・SSH 鍵・IP アドレス・マシン名は一切含まれないため、**今後マシンが増えても USB を作り直す必要はない**

### 2.1 事前調査・初期化用の共通 SystemRescue SSH ISO（任意・推奨）

Proxmox 公式 ISO には `sshd` が含まれないため、初回導入時に `/dev/disk/by-id/...` や GPU PCI アドレスを確認したり再利用ディスクを初期化したりする用途に、SystemRescue 公式 ISO へ `sysrescue.d/500-mlgate.yaml`（`nofirewall: true`・`copytoram: true`・`autorun` URL のみ）を埋め込む `provision/rescue_iso/build_rescue_iso.sh`（`just rescue-iso`）を用意する。

- 起動すると `GET http://192.168.200.2:8880/pve-rescue-init` を自動実行し、`GET /pve-ssh-keys` から管理用公開鍵一覧（`ml-gate` 鍵・SQLite のアクティブな `ml-admin` 登録鍵・任意の `ssh.admin_authorized_keys_path`）を取得して `/root/.ssh/authorized_keys` に配置して `sshd` を立ち上げる
- 同時に DHCP IPv4・物理 NIC（MAC / IP）・DMI・全ディスクの `/dev/disk/by-id/...`（既存 FS/パーティション状態付き）・GPU の `lspci` PCI アドレスと IOMMU グループを `POST /pve-rescue-report` へ送信し、`#admin` に `ssh root@<ip>` コマンド付きで自動投稿する
- ISO 自体に鍵やスクリプト本体を含めないため、鍵の追加・更新時も焼き直し不要

## 3. 物理マシンの導入フロー

### 3.1 現場で行う作業

1. 対象マシンの BIOS / UEFI で次を設定する
   - 仮想化支援と IOMMU（Intel VT-x & VT-d / AMD SVM & IOMMU）を **Enabled**
   - `Above 4G Decoding` を **Enabled**
   - `Secure Boot` を **Disabled**（RTX 3000 / 4000 系ノードでホスト側 `gpu-unlock` DKMS モジュールを読み込むため必須）
   - ブート優先順位を「内蔵システム SSD 優先（OS 未導入時のみ USB ブート、またはワンタイムブートメニューで USB 選択）」にする
2. LAN ケーブル（`192.168.200.0/22`）と共通 USB メモリを挿して電源を入れる

### 3.2 `ml-gate` の自動インストーラ応答（`POST /pve-install`）

USB から起動した Proxmox インストーラは、一時 DHCP で通信を確立し、マシンの全ハードウェア情報（全 NIC の MAC アドレス、マザーボード DMI、全接続ディスクのパス・モデル名・容量）を JSON で `ml-gate` に `POST` する。

| ケース | `ml-gate` の応答と動作 |
|---|---|
| **① `machines.yaml` に登録済み かつ 未ロック（`install_locked = 0`）の MAC** | そのノード専用の `answer.toml` を動的生成して HTTP `200` で返し、`state = 'installing'`・`install_locked = 1` に更新する。生成内容:<br>・ホスト名と静的 IP（`cidr = "192.168.200.xx/22"`, `gateway = "192.168.200.1"`）<br>・`ml-gate` 管理用 SSH 公開鍵＋SQLite のアクティブな `ml-admin` 公開鍵＋任意の追加ファイル鍵（`root-ssh-keys`）<br>・**`install_disk` 1 本だけ** を対象にした ZFS（`raid0` / single）設定（他の `2TB SSD` や `10TB HDD` には一切触れない）<br>・初回起動完了通知用の `[first-boot]` フック |
| **② すでにインストール済み（`install_locked = 1`）の MAC** | USB の抜き忘れによる 2 周目の誤消去を防ぐため、HTTP `403` を返してインストールを即中止する（管理者が意図的に再インストールするときだけ `mlgatectl node unlock-install <node>` で解除する） |
| **③ `machines.yaml` に未登録の未知 MAC（新品マシン）** | 誤消去防止のため HTTP `404` を返してインストーラを待機停止させ、**受け取った JSON（MAC アドレス、搭載 NVMe/SSD/HDD のモデル・容量一覧、システム名）をそのまま整形して Discord `#admin` に投稿** する。管理者は実機で調べることなくその情報を `machines.yaml` に追記して push し、マシンを再起動するだけで ① に進む |

## 4. インストール完了後の自動受け入れ（`onboarding`）

Proxmox VE のインストールが終わり再起動すると、`first-boot` フック（または `ml-gate` の疎通検知）をきっかけに、`ml-gate` が次の受け入れ手順を冪等に実行する（進捗は `#admin` に表示する）。

| # | 手順 | 内容 |
|---|---|---|
| 1 | API トークン発行と基本設定 | SSH で接続して `ml-gate` 専用の Proxmox API トークンを発行し、不要なサブスクリプション警告の抑止・Debian / Proxmox no-subscription リポジトリ・NTP を構成する |
| 2 | 追加ストレージプールの構成（`extra_pools` がある場合） | `install_disk`（OS ルート・`rpool`）と同一または使用中のデバイスでないことを `lsblk` / `blkid` で厳格に検証した上で、`fast`（2TB SSD 等 → ZFS プール `fast`）や `hdd`（10TB HDD 等 → LVM-thin プール `hdd`）を冪等に作成し、`pvesm` で Proxmox ストレージに登録する。再利用ディスクに未マウントの旧 FS やパーティションが残っている場合は、未公開かつ VM 0 台のノードに対して管理者 CLI `mlgatectl node wipe-extra <node> <pool> --yes` で OS・インポート済み ZFS プール・マウント済み・`pvesm` 登録済みを保護しつつ安全に初期化できる |
| 3 | IOMMU・VFIO・`gpu-unlock` 構成 | カーネル引数（`iommu=pt`）と `vfio-pci` モジュール、ホスト側での対象 GPU ドライバのブラックリスト（BMC の ASPEED VGA は除外、`desktop_display_pci` に Intel iGPU を指定した場合は `i915` / `xe` も対象化）を設定する。あわせて VFIO ピン留め環境でスラブ浪費と CPU 負荷のみを生む `ksmtuned` を無効化・停止し、`/sys/kernel/mm/ksm/run` に `2` を書き込んで KSM を停止する。VFIO 対象 ID の抽出時は、同一スロット上の同ベンダーかつ Display / HDMI Audio ファンクションのみを対象とし、APU（Ryzen 8700G 等）の同一スロットに同居する USB xHCI・PSP 等はバインドしない。`desktop_display_pci` が AMD iGPU（`1002`）のノードでは VFIO リセット対策として `/etc/udev/rules.d/99-mlgate-igpu-d3cold.rules` で `d3cold_allowed=0` を構成する。`machines.yaml` で `gpu_unlock: true` の RTX 3000 / 4000 系 GPU を搭載するノードでは、あわせてホスト側に `Zagitta/gpu-unlock`（固定コミットから `.deb` ビルド・導入）を入れ、`lspci -Dnn` で抽出した対象 PCI アドレスを `gpu_unlock.targets=...` と `softdep vfio-pci pre: gpu_unlock` で構成する。更新があれば initramfs / ブートローダーを更新して 1 回再起動し、復帰後に対象ノードでは `/sys/module/gpu_unlock` の読み込みを検証する |
| 4 | ハードウェアと IOMMU の自動検出・検証 | Proxmox API（`/nodes/{node}/status`・`/hardware/pci`）から CPU コア数・RAM 容量・全 GPU の PCI アドレスを収集して `machines.yaml` の `gpus` 枚数宣言および任意の `desktop_display_pci` と照合する。補助 iGPU（`gpus` 外の `desktop_display_pci`）は計算用 GPU リストから分離して `inventory.desktop_display_gpu` に記録し、計算用 GPU とも他の無関係な PCI デバイス（同一スロットの異ベンダー USB / PSP 等を含む）とも IOMMU グループが分離されていることを検証して `nodes.inventory` に保存する |
| 5 | Proxmox Firewall と監視の設定 | ノードの Firewall を有効化し、テナント VM 用の横通信遮断ルール（ゲートウェイ `.200.1` と `ml-smb` `.200.3:445` 以外の LAN 内通信を DROP）および `prometheus-node-exporter` を設定する |
| 6 | ゲスト VM テンプレートの構築 | そのノードの GPU ベンダーに対応する Debian 13 テンプレート（`default`=`9001`/`9011`、`desktop`=`9002`/`9012`）を `local-zfs` 上に自動ビルドしてテンプレート化する（`03_vm_templates.md`） |
| 7 | 動作確認と公開 | テスト VM のクローン・追加ディスクと GPU のアタッチ・起動・QEMU Guest Agent 応答・`shutdown`・`destroy` を通し、成功したら `nodes.state = 'active'` にして監視対象と `/request` 対象に加え、`#admin` と `#activity` に公開を投稿する |

## 5. ノードの取り外し

1. `machines.yaml` から削除（または `retire: true` を設定）すると、`nodes.state = 'retiring'` になり新規 `/request` と `/start` の受付を止める
2. そのノード上に VM を持つ利用者へ DM でデータ退避（`~/nas` へのコピーと `/destroy`）を案内し、未破棄 VM が 0 台になったら監視対象から外して `retired` にする
