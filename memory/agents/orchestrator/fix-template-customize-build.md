# Fix: テンプレート再構築 (`customize-*.sh`) 失敗の修正 (`fix-template-customize-build`)

## 段階 1: 計画

### 事象と原因分析
`pve-3070` で `mlgatectl node rebuild-templates --all` 実行時、`virt-customize (smp=8)` 開始から約 120 秒後に `customize-9021.sh: command exited with an error` で失敗した。

PR #85 の差分に 3 つのリスク要因がある：
1. `--smp 8` と `--memsize 4096` の組み合わせ：スワップなしの 4 GiB libguestfs アプライアンス内で `nvidia-open` の DKMS ビルドが 8 並列コンパイルすると OOM で kill され得る。
2. 外部リポジトリ（Docker / CUDA / NVIDIA Container Toolkit）を追加した**後**に `apt-get dist-upgrade` を実行していた（以前は Debian 標準リポジトリのみで先に `dist-upgrade` を完了していた）。
3. `linux-headers-amd64`・`dkms`・`nvidia-open`・`nvidia-container-toolkit` を 1 回の `apt-get install` にまとめたことで、`linux-headers` / `dkms` の構成完了前に `nvidia-open` の DKMS `postinst` が走る恐れがある。
4. `virt-customize` がデフォルトでスクリプト内の stdout/stderr を抑止するため、失敗時にどのコマンドがなぜ落ちたかログから特定できなかった。

### 修正方針
1. `_MAX_VIRT_CUSTOMIZE_SMP` を `8` → `4` に引き下げ（4 並列なら 4 GiB アプライアンス内で安全かつ高速）。
2. `_render_customize_script` のインストール順序を安全な形に戻しつつ `apt-get update` 2 回上限を維持：
   - 1 回目の `apt-get update` 直後（外部リポ追加前）に `dist-upgrade`、`qemu-guest-agent openssh-server cloud-init`（recommends 付き）、基本ツール群、および `nvidia` 時は `linux-headers-amd64 dkms` を先にインストールして完了させる。
   - 外部リポジトリ鍵・定義（Docker / CUDA / NVIDIA Container Toolkit、フル `desktop` 時は `i386`）を配置し、2 回目の `apt-get update` の後に `docker-ce` → `nvidia-open` + `dkms autoinstall` → `nvidia-container-toolkit` を順番にインストールする。
3. `virt-customize` 実行時の診断ログ改善：
   - `virt-customize` 出力を一時ログファイル（`/var/lib/mlgate-templates/virt-customize-<vmid>.log`）に保存し、失敗時のみ末尾 60 行を stderr へ出力して `finally` で削除する（成功時は無音、失敗時は原因コマンドとエラーを即特定可能）。

### テスト観点
- `tests/provision/test_node_onboard.py`:
  - `nproc=32` 時に `--smp 4` へクランプされること。
  - フルビルドの `customize-*.sh` において、`dist-upgrade` および `linux-headers-amd64 dkms` が `cuda-keyring` / `docker.list` 追加より**前**に実行され、`nvidia-open` は `linux-headers-amd64 dkms` とは別の `apt-get install` で実行され、それでも `apt-get update` は 2 回以下であること。
  - `virt-customize` 失敗時に一時ログ末尾が stderr へ出力される形式になっていること。

## 段階 2: テスト実装
- `tests/provision/test_node_onboard.py` で `--smp 4` クランプ、`dist-upgrade` および `linux-headers-amd64 dkms` が外部リポ追加前に完了すること、`nvidia-open` の分離インストール、`virt-customize -v` の失敗時 `tail -n 60` 出力を検証するよう更新し、実装前に red になることを確認。

## 段階 3: 機能実装
- `provision/node_onboard/templates.py` で `_MAX_VIRT_CUSTOMIZE_SMP = 4`、`dist-upgrade`・`qemu-guest-agent openssh-server cloud-init`・`linux-headers-amd64 dkms` の外部リポ前先行実行、`gpg --batch --yes --dearmor`、`nvidia-open` と `nvidia-container-toolkit` の分離インストール、`virt-customize -v` の一時ログ保存＋失敗時末尾 60 行 stderr 出力を実装。

## 段階 4〜5: 自己レビュー・ドキュメント
- `specs/03_vm_templates.md` と `CHANGELOG.md` の SMP 上限・順序・失敗ログ記述を同期。
