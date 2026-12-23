# VM ベースイメージを Ubuntu 24.04 から Debian 13 (Trixie) へ変更

## 段階 1: 計画

### 目的

ゲスト VM テンプレート（`raw` / `default` / `desktop`）および E2E インフラ VM テンプレート（VMID `9900`）のベースイメージを Ubuntu 24.04 LTS (`noble`) から Debian 13 (`trixie`) へ統一する。

### 設計判断と根拠

1. **ベース Cloud Image**
   - URL: `https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2`（HTTP 200 実在確認済み）
   - キャッシュパス: `/var/lib/vz/template/iso/debian-13-generic-amd64.qcow2`
   - `genericcloud`（`linux-image-cloud-amd64`）ではなく `generic`（標準カーネル `linux-image-amd64`）を採用。VFIO PCIe GPU パススルー、DRM、`amdgpu`、NVIDIA DKMS、CIFS (`nls_utf8`) 等に必要な物理・補助カーネルモジュールが揃っているため。
2. **Proxmox テンプレート名・VMID**
   - VMID は既存契約（`9000` / `9001` / `9002` / `9011` / `9012`）を維持するため `src/mlgate_core/` は変更不要。
   - テンプレート名は既存の `tpl-<distro>-<image>[-<vendor>]` 規約に合わせて変更:
     - `9000`: `tpl-debian-raw`
     - `9001`: `tpl-debian-default-nvidia`
     - `9002`: `tpl-debian-desktop-nvidia`
     - `9011`: `tpl-debian-default-amd`
     - `9012`: `tpl-debian-desktop-amd`
   - `_is_matching_template` が `name: {spec.name}` を照合するため、既存の `tpl-ubuntu-*` があるノードで再オンボードすれば自動的に旧テンプレートを破棄して `tpl-debian-*` へ再構築される。
   - E2E インフラテンプレート（`9900`）は `e2e-infra-debian-13`。
3. **公開インターフェース変更**
   - `provision.node_onboard.scripts.render_cloud_init_disable_ubuntu_user() -> str` を `render_cloud_init_disable_default_user() -> str` にリネーム（`provision.node_onboard.__init__` の `__all__` も同期）。0.x 方針に従い互換シムは残さず `CHANGELOG.md` に記録する。
4. **Debian 13 向けパッケージ・リポジトリ（実在確認済み）**
   - APT コンポーネント: `debian.sources`（DEB822）および `/etc/apt/sources.list` フォールバックで `main contrib non-free non-free-firmware` を有効化。
   - Docker Engine: `https://download.docker.com/linux/debian/gpg` + `deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian trixie stable`（HTTP 200 確認済み）。
   - NVIDIA: `linux-headers-amd64` + `dkms` + NVIDIA 公式 Debian 13 CUDA リポジトリ (`https://developer.download.nvidia.com/compute/cuda/repos/debian13/x86_64/cuda-keyring_1.1-1_all.deb`, HTTP 200 確認済み) + `nvidia-open` + ゲストカーネル (`/lib/modules/*/build`) 向け `dkms autoinstall` + `nvidia-container-toolkit`。非 `raw` ビルド時は `virt-customize --memsize 4096` を指定して DKMS ビルドの OOM を防ぐ。
   - AMD: Debian 13 標準カーネルの `amdgpu` + `firmware-amd-graphics`（`non-free-firmware`）+ `rocm-smi` + `amd-smi`（`main`、いずれも `Packages.gz` で実在確認済み。フォールバックで `firmware-amd-graphics rocm-smi`）。
   - Desktop: `firefox` → `firefox-esr`（`firefox` は Debian 13 に不在、`firefox-esr` は `main` に存在確認済み）。Sunshine は GitHub Releases 最新 API から `debian[-]?trixie[_-]amd64.deb`（現行アセット名 `sunshine_<ver>-1+debiantrixie_amd64.deb`）の URL を `jq` で取得して導入（未取得時は既存どおり `|| true`）。
5. **E2E (`e2e/`)**
   - `e2e/first-boot.sh`, `e2e/provision-cluster.sh`, `e2e/tofu/variables.tf` を Debian 13 (`debian-13-generic-amd64.qcow2`, `e2e-infra-debian-13`, `tpl-debian-*`) へ更新。

### テスト観点

- `tests/provision/test_node_onboard.py`:
  - `render_cloud_init_disable_default_user` が既定ユーザー無効化 cloud-config を返すこと
  - `select_required_templates` が `tpl-debian-*` の名前と正しい VMID を返すこと
  - `ensure_templates` が Debian 13 Cloud Image を取得し、生成されたカスタマイズスクリプトが Debian 13 リポジトリ・NVIDIA `nvidia-open` / `cuda-keyring` / `linux-headers-amd64` / `dkms`・AMD `firmware-amd-graphics` / `rocm-smi` / `amd-smi`・Desktop `firefox-esr` / Debian Trixie Sunshine を含み、Ubuntu (`noble` / `ubuntu-24.04`) を含まず、POSIX `sh -n` を通過すること
  - 旧 `tpl-ubuntu-*` テンプレートが存在するノードで `ensure_templates` を実行すると破棄して `tpl-debian-*` に置き換わること
- `tests/e2e/test_e2e_structure.py`:
  - `e2e/provision-cluster.sh` の 4 テンプレートが `tpl-debian-*` であること
  - `e2e/first-boot.sh` / `e2e/provision-cluster.sh` が `debian-13-generic-amd64.qcow2` を参照し `noble-server-cloudimg` を含まないこと

### リスクと対策

- `virt-customize` 環境では `uname -r` がホストカーネルになるため、`linux-headers-$(uname -r)` は使わず `linux-headers-amd64` を入れ、`/lib/modules/*` を走査して `dkms autoinstall -k "$kver"` を実行する。
- Sunshine の `.deb` アセット名はリリースバージョンを含む形式へ変更されていたため、固定 URL ではなく GitHub Releases API + `jq` で最新アセット URL を解決する。

## 段階 4: 自己レビュー結果と対応

- **指摘 1（重要・対応済み）**: `debian-13-generic-amd64.qcow2` の既定仮想ディスクサイズは 3 GB であり、Docker・GPU ドライバ・GNOME 等の導入時に `virt-customize` で ENOSPC となるリスクがあった。
  - **対応**: 非 `raw` テンプレート構築前に `qemu-img create -f qcow2 ...` + `virt-resize --expand /dev/sda1` でルートパーティションを拡張（本番 `templates.py` は `20G`、E2E `provision-cluster.sh` は最小 flavor `12G` 未満の `10G`）し、末尾に `apt-get clean` を追加した。
- **確認済み項目**:
  - 設計境界: `src/mlgate_core/` は変更なし、外部 I/O 混入なし。
  - 秘密情報・本番隔離: 新規ハードコードなし。
  - シェル安全性: 生成された全カスタマイズスクリプトが `sh -n` 通過、`e2e/*.sh` が `bash -n` 通過、DEB822 `debian.sources` の `sed` 書き換えと Sunshine GitHub Releases API の `jq` 正規表現を実データで検証済み。
  - リファクタ整理: 追加の冗長・抽象化はなく簡潔に保たれている。
