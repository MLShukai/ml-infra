# Proxmox VE 無人 OS インストールガイド

このガイドは、新規の物理 GPU マシンへ単体 Proxmox VE を共通 USB メモリ 1 本で無人インストールし、[`specs/10_machine_onboarding.md`](../specs/10_machine_onboarding.md) に基づいて `ml-gate` が自動受け入れ（`POST /pve-firstboot` → `active`）まで完了する手順をまとめたものです。

## 目的と自動化の仕組み

Proxmox 公式の `proxmox-auto-install-assistant`（`--fetch-from http`）と、`ml-gate` の無人導入 HTTP サーバー（`POST /pve-install` / `POST /pve-firstboot`、ポート `8880`）を組み合わせます。

- **共通 USB 1 本で全機種に対応**:

  - インストール ISO には `ml-gate` の URL（`http://192.168.200.2:8880/pve-install`）だけを埋め込みます。パスワードハッシュ・SSH 鍵・静的 IP・マシン名・ディスクパスは ISO に含めないため、**マシンが増えても USB を焼き直す必要はありません**。
  - モニター／キーボードでのホスト名入力やディスク分割の対話操作、ルーターでの MAC 固定 DHCP 予約は不要です。

- **自動構成される項目（`answer.toml`）**:

  - FQDN（`<node>.ml.local`）、キーボード（`en-us`）、タイムゾーン（`Asia/Tokyo`）
  - `root` のパスワードハッシュと管理用 SSH 公開鍵（`/etc/ml-gate/ssh/id_ed25519.pub`、SQLite 登録済みのアクティブな `ml-admin` ユーザーの公開鍵、および任意の `/etc/ml-gate/ssh/admin_authorized_keys`）
  - 静的 IP（`192.168.200.xx/22`、ゲートウェイ `192.168.200.1`、DNS `192.168.200.1`）
  - **`install_disk` 1 本だけ** を対象とした ZFS（`raid0` / single）設定（セカンダリ SSD や大容量 HDD には一切触れません）
  - 初回起動時に `http://192.168.200.2:8880/pve-firstboot` を叩く `[first-boot]` フック

- **事前調査・初期化用の共通 SSH ライブ ISO（SystemRescue ベース）**:

  - 初回導入時に BMC コンソールで `/dev/disk/by-id/...` や GPU の PCI アドレスを調べたり、再利用ディスクの旧 FS/パーティションを `wipefs` したりする手打ち作業をなくすため、SystemRescue 公式 ISO に `http://192.168.200.2:8880/pve-rescue-init` だけを埋め込んだ共通レスキュー SSH ISO（`just rescue-iso`）も併用できます。
  - ISO 自体には鍵もスクリプト本体も入れないため、管理者の鍵を追加・更新しても焼き直し不要です。起動すると `ml-gate` から公開鍵一覧（`GET /pve-ssh-keys`）を取得して `sshd` を立ち上げ、接続用 `ssh root@<ip>` コマンド・MAC・全ディスクの `/dev/disk/by-id/...`（FS/パーティション状態付き）・GPU の PCI アドレスと IOMMU グループを `#ml-admin` に自動投稿します。

______________________________________________________________________

## 準備物

1. **Proxmox VE 公式 ISO**（例: `proxmox-ve_9.3-1.iso`）
2. **自動インストール ISO 作成ツール（`proxmox-auto-install-assistant`）**
   - Debian / Proxmox VE 環境に導入済みの状態で [`provision/pve_iso/build_iso.sh`](../provision/pve_iso/build_iso.sh) を実行します。
3. **USB メモリ**（または BMC / IPMI の Virtual Media 機能）
4. **稼働中の `ml-gate`（`192.168.200.2:8880`）**
   - 少なくとも `just gate-bootstrap` 済みで、`ml-gate` デーモン（`ml-gate.service` またはテスト起動）が `:8880` を待ち受けている状態にします。

______________________________________________________________________

## ステップ 1: 共通インストール USB の作成（初回 1 回のみ）

1. **自動インストール ISO を生成する**

   リポジトリ直下で `just pve-iso`（または `build_iso.sh`）を実行します。

   ```bash
   # 既定値: SOURCE_ISO=artifacts/proxmox-ve-source.iso, OUTPUT_ISO=artifacts/proxmox-ve-auto.iso,
   # FETCH_URL=http://192.168.200.2:8880/pve-install
   bash provision/pve_iso/build_iso.sh \
     --source ~/Downloads/proxmox-ve_9.3-1.iso \
     --output artifacts/proxmox-ve-auto.iso \
     --url http://192.168.200.2:8880/pve-install
   ```

   `justfile` の既定パス（`artifacts/proxmox-ve-source.iso`）に公式 ISO を置いた場合は次でも作成できます。

   ```bash
   just pve-iso
   ```

2. **USB メモリへ書き込む（または BMC Virtual Media にマウントする）**

   ```bash
   # 例: /dev/sdX が USB メモリの場合（デバイス名を必ず確認してください）
   sudo dd if=artifacts/proxmox-ve-auto.iso of=/dev/sdX bs=4M status=progress oflag=sync
   ```

3. **（推奨）事前調査・初期化用の共通 SystemRescue SSH ISO を作成する**

   公式の SystemRescue ISO を `artifacts/systemrescue-source.iso` に置き、`just rescue-iso`（内部で `sysrescue-customize` または `xorriso` を使用）を実行します。

   ```bash
   just rescue-iso
   # またはパス・URL を明示指定:
   bash provision/rescue_iso/build_rescue_iso.sh \
     --source ~/Downloads/systemrescue-11.03-amd64.iso \
     --output artifacts/systemrescue-mlgate-ssh.iso \
     --url http://192.168.200.2:8880/pve-rescue-init
   ```

   - この ISO は `sysrescue.d/500-mlgate.yaml` に `nofirewall: true`・`copytoram: true`・`autorun` URL のみを埋め込みます（鍵や秘密情報は含みません）。
   - SSH 許可鍵は `ml-gate` の管理用鍵（`/etc/ml-gate/ssh/id_ed25519.pub`）、SQLite に登録済みのアクティブな `ml-admin` ユーザーの公開鍵（`/add-key` で即時反映）、および任意の `/etc/ml-gate/ssh/admin_authorized_keys`（ファイル変更後は `ml-gate.service` 再起動で反映）から動的配信されます。
   - 物理 USB の場合は Ventoy を使うと `proxmox-ve-auto.iso` と `systemrescue-mlgate-ssh.iso` を 1 本に同居させられます。BMC 機なら Virtual Media を切り替えるだけで使えます。

______________________________________________________________________

## ステップ 2: 対象マシンの BIOS / UEFI 設定

電源投入後、BIOS / UEFI セットアップ画面で次を設定します。

1. **仮想化支援と IOMMU を有効化**:
   - Intel 機: **Intel VT-x** および **Intel VT-d** を **Enabled**
   - AMD 機: **AMD SVM** および **IOMMU** を **Enabled**
2. **PCIe アドレス空間拡張と Secure Boot の設定**:
   - **Above 4G Decoding** を **Enabled**（マルチ GPU 機や大容量 VRAM GPU のパススルーに必須）
   - **Secure Boot** を **Disabled**（RTX 3000 / 4000 系ノードでホスト側の `gpu-unlock` DKMS モジュールを読み込むため必須）
   - Re-Size BAR Support がある場合は構成に応じて確認（必要に応じ Enabled / Auto）
3. **ブート優先順位の設定**:
   - 内蔵システム SSD（`install_disk`）を第 1 ブート優先に設定し、初回導入時だけワンタイムブートメニュー（`F11` / `F12` 等）から共通 USB（または Virtual Media）を起動します。

______________________________________________________________________

## ステップ 3: 共通 USB による無人インストールフロー

単体ノードの導入は「未知 MAC 検出（`404`）→ `machines.yaml` 追記 → 再起動で本インストール（`200`）→ 初回起動で自動受け入れ（`POST /pve-firstboot`）」の流れで進みます。

1. **初回ブート（事前調査・ディスク特定）**

   - **方法 A（推奨・SSH で事前調査）**: 対象マシンを共通 SystemRescue SSH ISO（`systemrescue-mlgate-ssh.iso`）から起動すると、自動で `sshd` が待ち受けになり、`#ml-admin` に `ssh root@192.168.200.2xx`・MAC・全ディスクの `/dev/disk/by-id/...`（モデル・容量・既存 FS/パーティション状態）・GPU の PCI アドレスと IOMMU グループが投稿されます。必要に応じて手元 PC からそのまま SSH 接続して再利用ディスクを `wipefs -a` / `sgdisk --zap-all` で初期化できます。
   - **方法 B（Proxmox 自動インストール ISO のみ）**: 対象マシンに LAN ケーブル（`192.168.200.0/22`）を接続し、共通 Proxmox USB から起動します。Proxmox 自動インストーラは一時 DHCP（`192.168.200.200–254`）で通信を確立し、`http://192.168.200.2:8880/pve-install` に `POST` します。未登録 MAC の場合、`ml-gate` は誤消去を防ぐため HTTP `404` を返して停止し、MAC と DMI 情報を `#ml-admin` に投稿します。

2. **`machines.yaml` への追記と同期**

   - 管理者は実機を調べ直す必要なく、`#ml-admin` の投稿内容を見て [`machines.yaml`](../machines.yaml) の `nodes:` にノード定義を追記します（`ip`・`mac`・`install_disk`・`gpus`、必要に応じて `extra_pools` の `fast`/`hdd` や `allow_flavors`・`pci_devices`）。
   - git に commit & push し、`ml-gate` へ反映します（5 分周期の自動同期を待つか、即時に `just ctl node sync` を実行します）。

   ```bash
   vim machines.yaml
   git commit -am "chore(machines): add <node-name>"
   git push
   just ctl node sync
   ```

3. **再起動と本インストール実行（`200` `answer.toml` + `install_locked = 1`）**

   - 対象マシンを再起動し、再度共通 USB から起動します。
   - `ml-gate` は登録済みかつ未ロックの MAC に対してアトミックに `install_locked = 1`・`state = 'installing'` を記録し、そのノード専用の `answer.toml` を HTTP `200` で返します（`#ml-admin` にも通知されます）。
   - Proxmox インストーラは `install_disk` のみを ZFS（`local-zfs`）として自動インストールし、完了後に再起動します（内蔵 SSD 優先のブート順にしていれば USB を抜いてもそのまま Proxmox VE が起動します。安全のため作業完了後に USB を抜いてください）。

4. **初回起動後の自動受け入れ（`POST /pve-firstboot`）**

   - Proxmox VE の初回起動時、`[first-boot]` フックが `http://192.168.200.2:8880/pve-firstboot` を呼び出します。
   - `node.state == "installing"` の場合のみ `ml-gate` が自動受け入れ（`onboard_node`）を開始し、API トークン発行・`fast`/`hdd` プール構築・IOMMU/VFIO 構成（RTX 3000 / 4000 系ノードではホスト側 `gpu-unlock` の自動導入と `gpu_unlock.targets` 設定を含む）・PCIe/IOMMU グループ検証・Proxmox Firewall と `node_exporter` 設定・Debian 13 テンプレート（`9001`–`9012`）構築・スモークテストまでを一貫して実行し、完了すると `state = 'active'` で公開されます。

______________________________________________________________________

## ステップ 4: 再インストール保護（`403`）と意図的なロック解除

- **誤消去防止（`403 Forbidden`）**:

  - すでに `install_locked = 1` のノードが USB 挿し忘れなどで再度共通 USB から起動すると、`POST /pve-install` は HTTP `403` を返してインストールを即座に中止し、`#ml-admin` へ警告を投稿します。これにより運用中ノードのディスクが上書きされることはありません。

- **意図的な再インストール時のロック解除**:

  - 保守や OS 入れ直しで意図的に再インストールしたい場合だけ、管理者 CLI でロックを解除して `pending_install` に戻してから共通 USB で再起動してください。

  ```bash
  just ctl node unlock-install <node-name>
  ```

- **Proxmox 導入後の `extra_pools`（`fast` / `hdd`）安全初期化**:

  - 再利用ディスクに古いファイルシステムやパーティションが残っていると、`onboard` の安全ガード（`check_safe_extra_disk`）が誤消去防止のため停止します。レスキュー ISO で消去し忘れた場合でも、OS 導入後の未公開ノード（`pending_install` / `installing` / `onboarding` かつ未破棄 VM が 0 台）であれば、CLI から安全ガード付きで初期化して再オンボードできます。
  - `install_disk`・`rpool` および全インポート済み ZFS プール・アクティブなマウントポイント・`pvesm` 登録済みストレージはいずれも厳格に保護され拒否されます。

  ```bash
  just ctl node wipe-extra <node-name> fast --yes
  just ctl node wipe-extra <node-name> hdd --yes
  just ctl node onboard <node-name>
  ```

______________________________________________________________________

## 次のステップ

受け入れ進捗と公開通知は `#ml-admin` / `#ml-activity` で確認できます。途中で一時エラーが出た場合や手動で再実行したい場合は、[`docs/operator-setup.md`](operator-setup.md) の **「ステップ 3: Proxmox VE ノードの無人導入と受け入れ・取り外し」**（`just ctl node onboard <node-name>`）を参照してください。
