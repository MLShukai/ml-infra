# Proxmox VE 無人 OS インストールガイド

新規の物理 GPU マシンへ共通 USB 1 本で Proxmox VE を無人導入し、[`specs/10_machine_onboarding.md`](../specs/10_machine_onboarding.md) に基づいて `ml-gate` が自動受け入れ（`POST /pve-firstboot` → `active`）まで完了する手順です。

> *ISO には `ml-gate` の URL だけを埋め込み、パスワード・SSH 鍵・静的 IP・ディスクパスは含めないため、**マシンが増えても USB を焼き直す必要はありません**。*

______________________________________________________________________

## 1. 仕組みと事前準備

Proxmox 公式の `proxmox-auto-install-assistant`（`--fetch-from http`）と、`ml-gate` の無人導入 HTTP サーバー（`:8880`）を組み合わせます。

- **必要なもの**:
  1. Proxmox VE 公式 ISO（例: `proxmox-ve_9.3-1.iso`）＋ `proxmox-auto-install-assistant`
  2. USB メモリ（または BMC Virtual Media）
  3. 稼働中の `ml-gate`（`192.168.200.2:8880`、`just gate-bootstrap` 済み）

<details>
<summary>answer.toml で自動構成される項目と事前調査用 SystemRescue ISO の仕組み</summary>

- **自動構成される項目**: FQDN（`<node>.ml.local`）、キーボード（`en-us`）、タイムゾーン（`Asia/Tokyo`）、`root` パスワードハッシュ、管理用 SSH 公開鍵（`/etc/ml-gate/ssh/id_ed25519.pub`・アクティブな `ml-admin` 公開鍵・任意の `admin_authorized_keys`）、静的 IP（`192.168.200.xx/22`）、**`install_disk` 1 本のみ**への ZFS（`raid0`/single）構成、`[first-boot]` フック。
- **SystemRescue SSH ライブ ISO（任意・推奨）**: `http://192.168.200.2:8880/pve-rescue-init` のみを埋め込み、起動時に `GET /pve-ssh-keys` で管理鍵を取得して `sshd` を立ち上げ、`ssh root@<ip>`・MAC・`/dev/disk/by-id/...`（FS 状態付き）・GPU PCI/IOMMU を `#ml-admin` に自動投稿します。

</details>

______________________________________________________________________

## 2. 共通インストール USB の作成（*初回 1 回のみ*）

1. **Proxmox 無人インストール ISO の生成と書き込み**

   公式 ISO を `artifacts/proxmox-ve-source.iso` に置き、`just pve-iso` を実行して USB へ書き込みます（*明示パス指定は [`provision/pve_iso/build_iso.sh`](../provision/pve_iso/build_iso.sh) に `--source` / `--output` / `--url` を渡す*）。

   ```bash
   just pve-iso
   # /dev/sdX は対象 USB デバイス名に置き換え（誤指定に注意）
   sudo dd if=artifacts/proxmox-ve-auto.iso of=/dev/sdX bs=4M status=progress oflag=sync
   ```

2. **（推奨）事前調査・初期化用 SystemRescue SSH ISO の作成**

   公式 SystemRescue ISO を `artifacts/systemrescue-source.iso` に置いて生成します。Ventoy を使えば 1 本の USB に両方の ISO を同居できます。

   ```bash
   just rescue-iso
   ```

   > *詳細指定は `bash provision/rescue_iso/build_rescue_iso.sh --source <iso> --output artifacts/systemrescue-mlgate-ssh.iso --url http://192.168.200.2:8880/pve-rescue-init` を使用します。管理用 SSH 鍵を更新しても ISO の焼き直しは不要です（`ml-admin` の `/add-key` は即時反映、`admin_authorized_keys` は `ml-gate.service` 再起動で反映）。*

______________________________________________________________________

## 3. 対象マシンの BIOS / UEFI 設定

| 設定項目                | 推奨値           | 理由                                                              |
| ----------------------- | ---------------- | ----------------------------------------------------------------- |
| **Intel VT-x / VT-d**   | **Enabled**      | 仮想化支援と IOMMU 有効化（Intel 機）                             |
| **AMD SVM / IOMMU**     | **Enabled**      | 仮想化支援と IOMMU 有効化（AMD 機）                               |
| **Above 4G Decoding**   | **Enabled**      | マルチ GPU・大容量 VRAM GPU パススルーに必須                      |
| **Secure Boot**         | **Disabled**     | RTX 3000 / 4000 系でホスト側 `gpu-unlock` DKMS を読み込むため必須 |
| **Re-Size BAR Support** | *構成に応じ確認* | 必要に応じ Enabled / Auto                                         |
| **ブート優先順位**      | 内蔵 SSD 第 1    | 初回のみワンタイムブートメニュー（`F11`/`F12` 等）から USB 起動   |

______________________________________________________________________

## 4. 無人インストールと自動受け入れフロー

*「未知 MAC 検出（`404`）→ `machines.yaml` 追記 → 再起動で本インストール（`200`）→ 自動受け入れ（`POST /pve-firstboot`）」の順に進みます。*

1. **初回ブート（事前調査・ディスク特定）**

   - **方法 A（推奨・SystemRescue SSH ISO）**: 起動すると `#ml-admin` に `ssh root@192.168.200.2xx`・MAC・全ディスク `/dev/disk/by-id/...`・GPU PCI/IOMMU が投稿されます。再利用ディスクはそのまま SSH 接続して `wipefs -a` / `sgdisk --zap-all` で初期化できます。
   - **方法 B（Proxmox ISO のみ）**: LAN 接続のうえ起動すると一時 DHCP から `POST /pve-install` が呼ばれ、未登録 MAC は誤消去防止のため `404` で停止し MAC・DMI 情報を `#ml-admin` へ通知します。

2. **`machines.yaml` への追記と同期**

   `#ml-admin` の情報を元に [`machines.yaml`](../machines.yaml) の `nodes:`（`ip`・`mac`・`install_disk`・`gpus`、必要に応じ `extra_pools`・`allow_flavors`・`pci_devices`）を追記して push し、同期します。

   ```bash
   vim machines.yaml
   git commit -am "chore(machines): add <node-name>"
   git push
   just ctl node sync
   ```

3. **再起動と本インストール（`200` + `install_locked = 1`）**

   対象マシンを再起動して共通 USB から起動すると、`ml-gate` がアトミックに `install_locked = 1`・`state = 'installing'` を記録し、専用の `answer.toml` を返します。`install_disk` のみが ZFS（`local-zfs`）としてインストールされ、再起動します。

   > *安全のため完了後に USB を抜いてください。*

4. **自動受け入れ（`POST /pve-firstboot`）**

   Proxmox VE 初回起動時に `[first-boot]` フックが `POST /pve-firstboot` を呼び出し、`node.state == "installing"` のとき自動で `onboard_node`（API トークン発行・`fast`/`hdd` 構築・IOMMU/VFIO と RTX 3000/4000 系 `gpu-unlock` 設定・Firewall・`node_exporter`・Debian 13 テンプレート `9001`–`9012`・スモークテスト）が走り、完了すると `state = 'active'` で公開されます。

______________________________________________________________________

## 5. 再インストール保護と導入後のディスク初期化

- **再インストール保護（`403 Forbidden`）**: `install_locked = 1` のノードが再び共通 USB から起動すると `POST /pve-install` は `403` を返して即停止し、`#ml-admin` へ警告します。意図的に OS を入れ直す場合のみロックを解除してください。

  ```bash
  just ctl node unlock-install <node-name>
  ```

- **導入後の `extra_pools`（`fast` / `hdd`）安全初期化**: 再利用ディスクに旧 FS/パーティションが残って `onboard` が停止した場合でも、未公開ノード（`pending_install` / `installing` / `onboarding` かつ未破棄 VM が 0 台）であれば安全ガード付きで初期化できます（*`install_disk`・`rpool`・インポート済み ZFS・アクティブマウント・`pvesm` 登録済み領域は拒否されます*）。

  ```bash
  just ctl node wipe-extra <node-name> fast --yes
  just ctl node wipe-extra <node-name> hdd --yes
  just ctl node onboard <node-name>
  ```

> *受け入れ進捗と公開通知は `#ml-admin` / `#ml-activity` で確認できます。手動再実行などの詳細は [`docs/operator-setup.md`](operator-setup.md) の **「3. Proxmox VE ノードの無人導入と受け入れ・取り外し」** を参照してください。*
