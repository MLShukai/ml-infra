# PR 3: desktop イメージ起動・初期化の高速化 (`desktop-init-speedup`)

## 段階 1: 計画

### 目的
`desktop` イメージ VM の `/request`・`/start`・`/restart` で時間がかかっている GDM3 初回二重起動、`dconf update`・`setcap` の毎回実行、十数回の `runuser`（PAM セッション開閉）、および不要なサービス再起動・長めのポーリング間隔を安全に削減する。

### 公開インターフェース
- `provision/node_onboard/scripts.py`:
  - `render_gdm_wait_config_dropin() -> str` を追加（`[Unit]\nConditionPathExists=/etc/gdm3/mlgate-configured\n`）。
  - `render_desktop_dconf_profile() -> str` と `render_desktop_dconf_defaults() -> str` を追加し、テンプレートビルド時と `mlgate-desktop-init.sh` の設定源を一貫化。
- `provision/node_onboard/mlgate-desktop-init.sh`:
  - CLI 契約（`--json-stdin`）・JSON 入力/出力契約・既存のテスト用環境変数フック（`MLGATE_*`）・`configure_display_gpu_policy()` 関数シグネチャ・`SUNSHINE_CONF` 生成ブロックは不変。
  - Proxmox QGA `file-write` 上限（base64 60 KiB）を維持。
- `provision/node_onboard/templates.py`:
  - `desktop` テンプレートのビルド時に `gdm3` の `10-mlgate-wait-config.conf` drop-in、dconf プロファイル・デフォルト設定＋`dconf update`、および `sunshine` への `setcap` を事前適用する。

### 実装ステップ
1. `provision/node_onboard/scripts.py` & `templates.py`:
   - `render_gdm_wait_config_dropin()`、`render_desktop_dconf_profile()`、`render_desktop_dconf_defaults()` を追加。
   - `_stage_host_assets()` でこれらをホストステージへ配置し、`desktop` テンプレートの `virt-customize` にコピー＋`_render_customize_script()` で `dconf update` と `setcap cap_sys_admin,cap_sys_nice+p` を事前実行する。
2. `provision/node_onboard/mlgate-desktop-init.sh`:
   - `/etc/gdm3/mlgate-configured` マーカーを GDM3 起動前に配置する（初回起動の GDM3 二重起動を防止し、2 回目以降はブート時に 1 回で自動ログイン起動）。
   - `ensure_desktop_dconf()` を切り出し、`/etc/dconf/profile/user` と `/etc/dconf/db/local.d/00-mlgate-desktop` が変更されたときのみ `dconf update` を実行（環境変数 `MLGATE_DCONF_ROOT` でテスト可能）。
   - 補助グループ（`input`, `video`, `render`）のうち未所属分のみ 1 回の `usermod -aG` で追加。
   - `/var/lib/systemd/linger/${USERNAME}` が既にあれば `loginctl enable-linger` をスキップ。
   - ユーザーセッション内の `gsettings` / `grdctl` / `systemctl --user` 設定を少ない `runuser` 呼び出しにバッチ化し、`gnome-keyring-daemon` / `gnome-remote-desktop` / `Sunshine` は設定変更・パスワード変更・GDM 再起動・未起動時のみ再起動する。
   - D-Bus / Wayland / ポート待機のポーリング間隔を `0.5s` → `0.2s` に短縮（上限時間は維持。Mutter modeset 安定化の `sleep 2` は安全のため維持）。

### テスト観点
- `tests/provision/test_node_onboard.py`:
  - `render_gdm_wait_config_dropin()` が `ConditionPathExists=/etc/gdm3/mlgate-configured` を出力し、`desktop` テンプレートのカスタマイズスクリプトに `dconf update` と `setcap` が含まれること（`sh -n` 構文通過含む）。
  - `mlgate-desktop-init.sh` の `ensure_desktop_dconf()` が初回のみファイル作成＋`dconf update` を実行し、2 回目は内容一致のため `dconf update` をスキップすること。
  - 既存の `test_guest_init_script_fits_proxmox_qga_file_write_limit`・`test_desktop_init_display_gpu_policy_supports_igpu_and_dual_nvidia`・`test_desktop_init_sunshine_conf_merges_csrf_allowed_origins`・`test_desktop_template_customize_script_valid_shell_and_sunshine_jq_filter` がすべて通過すること。

### リスクと緩和策
- 既存テンプレート（drop-in なし）上の VM との互換性: `mlgate-desktop-init.sh` は `/etc/gdm3/mlgate-configured` を書くだけなので旧テンプレートでも問題なく動作する。
- GDM3 再起動後の Mutter 安定化: 既存の `sleep 2` は削らず維持し、画面キャプチャ失敗等の不安定化を防ぐ。
- `gnome-remote-desktop` / `Sunshine` の再起動スキップ: パスワード指定あり・設定変更あり・GDM 再起動あり・未 active・未 listen のいずれか 1 つでも該当すれば確実に再起動する安全側条件にする。

## 段階 2: テスト実装
- `tests/provision/test_node_onboard.py` に `ensure_desktop_dconf` の変更検知テストおよび `desktop` テンプレートの GDM drop-in / `dconf update` / `setcap` 事前適用テストを追加し、実装前に全件 red になることを確認。

## 段階 3: 機能実装
- `scripts.py` / `__init__.py` / `templates.py` に `render_gdm_wait_config_dropin`, `render_desktop_dconf_profile`, `render_desktop_dconf_defaults` およびビルド時事前適用を追加。
- `mlgate-desktop-init.sh` の `/etc/gdm3/mlgate-configured` マーカー、`ensure_desktop_dconf()`、補助グループ一括追加、`loginctl enable-linger` スキップ、`configure_rdp_service()` / `configure_sunshine_service()` の `runuser` バッチ化＋定常時再起動スキップ、ポーリング間隔 `0.2s` 化を実装。
- 計画外の判断:
  - `run_as_user` 内からパスワードファイルを安全に読むため、`TMP_DIR` を `0711` とし `USER_PASS_FILE` を `0400` (`TARGET_UID:TARGET_GID`) で作成する方式を採用（コマンド引数・環境変数に秘密を載せず、かつ他ユーザーから隔離）。
  - 既存の `test_json_stdin_heredoc_preserves_outer_stdin` が旧実装の個別 `run_as_user grdctl ...` 行の文字列スライスに依存していたため、切り出した `configure_rdp_service()` / `configure_sunshine_service()` を実実行する形へ更新（加えて定常時の再起動スキップも検証）。
- `bash -n` および `just run`（677 passed, pyright 0 errors）通過。

## 段階 4: リファクタリング・自己レビュー
- `git diff` を通し確認。`virt-customize` の `--copy-in` → `--run` 実行順序、旧テンプレートとの後方互換性、秘密ファイル権限、QGA 60 KiB 上限、Mutter 安定化 `sleep 2` の維持すべて問題なし。追加の整理点なし。

## 段階 5: ドキュメント
- `CHANGELOG.md` の `## [Unreleased]` に変更点を追記。
