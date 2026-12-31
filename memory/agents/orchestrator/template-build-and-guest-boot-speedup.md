# PR 4: テンプレート構築・ゲストブート基盤の高速化 (`template-build-and-guest-boot-speedup`)

## 段階 1: 計画

### 目的
1. 新規・既存 VM（`default` / `desktop` 共通）のゲスト OS ブート時間自体を短縮する（GRUB メニュー待機 0 秒化 + `cloud-init` の Proxmox 専用データソース限定による不要メタデータ探索の排除）。
2. `onboard` / `rebuild-templates` のテンプレート構築時間（10〜30 分）を大幅に短縮する（`virt-customize --smp` マルチコア化、`default` → `desktop` 差分ビルド、`apt-get update` 統合）。

### 公開インターフェース
- `provision/node_onboard/scripts.py` / `provision/node_onboard/__init__.py`:
  - `render_guest_grub_boot_cfg() -> str` を追加（`GRUB_TIMEOUT=0`, `GRUB_RECORDFAIL_TIMEOUT=0`, `GRUB_TIMEOUT_STYLE=hidden`）。
  - `render_cloud_init_disable_default_user() -> str` に `datasource_list: [ NoCloud, ConfigDrive, None ]` 等を追加（既存の `users: []`, `disable_root: true` を維持）。
- `provision/node_onboard/templates.py`:
  - `ensure_templates` / `rebuild_templates` の公開シグネチャは不変。
  - `_render_customize_script(spec, *, base_already_customized: bool = False) -> str` に差分ビルド用フラグを追加（既存呼び出し互換）。

### 実装ステップ
1. `provision/node_onboard/scripts.py` & `__init__.py`:
   - `render_cloud_init_disable_default_user()` に Proxmox 向け高速化設定（`datasource_list: [ NoCloud, ConfigDrive, None ]`, `apt_preserve_sources_list: true`, `package_update: false`, `package_upgrade: false`）を追加。
   - `render_guest_grub_boot_cfg()` を追加し export。
2. `provision/node_onboard/templates.py`:
   - `_detect_virt_customize_smp(runner) -> int`: ホスト `nproc` から `1..8` の範囲で `--smp` を決定（失敗時 `2`）。
   - `_stage_host_assets()`: `99-mlgate-boot.cfg` をステージへ配置し、全テンプレートの `virt-customize` で `/etc/default/grub.d` にコピー＋カスタマイズスクリプト内で `update-grub || true` を実行。
   - `_render_customize_script()`:
     - フルビルド時: `debian.sources` 編集を冒頭へ寄せ、外部リポジトリ鍵・定義と `i386` を先にまとめて配置することで `apt-get update` を最大 6 回 → 2 回へ統合。
     - 差分ビルド時（`base_already_customized=True`, `spec.image == "desktop"`）: `default` ベースの上に `i386`・GNOME・Sunshine・`setcap`・`dconf update`・desktop unit 有効化・クリーンアップのみを実行。
   - `ensure_templates()` / `rebuild_templates()`:
     - 同一ベンダーで `default` と `desktop` の両方をビルドするとき、`default` の `work-<vmid>.img` を保持して `desktop` ビルドへ引き継ぎ（`mv -f` でゼロコピー再利用）、`virt-resize` とベース OS/Docker/NVIDIA DKMS 再ビルドをスキップする。`finally` で全一時ファイルを確実に削除。

### テスト観点
- `tests/provision/test_node_onboard.py`:
  - `render_cloud_init_disable_default_user()` が `NoCloud` / `ConfigDrive` の `datasource_list` を含むこと、`render_guest_grub_boot_cfg()` が `GRUB_TIMEOUT=0` を含むこと。
  - `ensure_templates` で `default` + `desktop` を両方ビルドするとき:
    - `virt-customize` に `--smp` が渡されること（`nproc` 出力から最大 8 にクランプ）。
    - `default` の作業イメージが `desktop` に引き継がれ、`virt-resize` は 1 回のみ実行され、`desktop` のカスタマイズスクリプトは `nvidia-open` / `docker-ce` を再インストールしないこと。
    - `desktop` 単体ビルド（`default` が既存）のときは従来通り `virt-resize` ＋フルビルドにフォールバックすること。
  - フルビルド・差分ビルド両方のカスタマイズスクリプトが `sh -n` 構文チェックを通り、フルビルドの `apt-get update` が 2 回以下であること。

### リスクと緩和策
- `default` が既に存在し `desktop` だけ再作成するケース: `preserved_base_imgs` に存在しないため自動的に従来のフルビルド（`virt-resize` あり、`base_already_customized=False`）へフォールバック。
- ビルド途中失敗時の一時ファイル残留: `ensure_templates` / `rebuild_templates` 側の `try ... finally` で保持中の全一時ワークイメージを確実に `rm -f` する。
- `cloud-init` データソース制限: Proxmox VE は `NoCloud` または `ConfigDrive` しか使用しないため、`[ NoCloud, ConfigDrive, None ]` は Proxmox VE 上のあらゆる `citype` 設定と互換。

## 段階 2: テスト実装
- `tests/provision/test_node_onboard.py` に `cloud-init` 高速化設定・GRUB タイムアウト 0・`virt-customize --smp`・`default`→`desktop` 差分ビルド・`desktop` 単体時のフルビルドフォールバック・`apt-get update` 回数削減・`sh -n` 構文検証テストを追加し、実装前に red になることを確認。

## 段階 3: 機能実装
- `scripts.py` / `__init__.py` に `render_guest_grub_boot_cfg()` と `render_cloud_init_disable_default_user()` の Proxmox 専用データソース設定を追加。
- `templates.py` に `_detect_virt_customize_smp()`、`_render_desktop_layer_lines()`、`base_already_customized` 差分ビルド、`apt-get update` 統合（最大 6 回→2 回）、`ensure_templates` / `rebuild_templates` での作業イメージ引き継ぎ＋確実な `finally` クリーンアップを実装。
- `just run`（678 passed, pyright 0 errors）通過。

## 段階 4: リファクタリング・自己レビュー
- `git diff provision/` を通し確認。`default`→`desktop` ビルド順保証、一時イメージの例外時クリーンアップ、`desktop` 単体ビルドのフォールバックすべて問題なし。追加の整理点なし。

## 段階 5: ドキュメント
- `CHANGELOG.md` の `## [Unreleased]` と `specs/03_vm_templates.md` §3.1 を更新。
