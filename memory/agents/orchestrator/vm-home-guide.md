# VM ホームディレクトリ簡易ガイド（`~/README.txt`）

## 段階 1: 計画

### 要件

- プロビジョニングされたゲスト VM のホームディレクトリに、`cat` でそのまま表示できる簡便なガイド／README を用意する
- ホーム直下の各ディレクトリ（`~`, `~/fast`, `~/hdd`, `~/nas`, `~/datasets`）の用途・寿命に加えて、VM の基本環境・注意事項・よく使う Discord コマンド・詳細ガイド URL を簡潔にまとめる

### 設計判断

1. **配置パス**: `~/README.txt`
   - `ls ~` で目に入りやすく、`cat ~/README.txt` で装飾ノイズなしに読めるプレーンテキストとする
2. **配置方法**: `provision/node_onboard/mlgate-guest-init.sh` 内に `write_home_guide()` 関数を追加し、すべてのマウント処理完了後に原子的に生成・置換（`mktemp` + `chmod 0644` + `chown "${TARGET_UID}:${TARGET_UID}"` + `mv -f`）する
   - `HttpxProxmoxHypervisor.configure_guest` は毎回実行前に QGA `file-write` で最新の `mlgate-guest-init.sh` をゲストへ同期するため、既存 Proxmox テンプレートの再ビルドなしで新規 VM・再開 VM の両方に即時反映される
   - 実行時点の実マウント状態（`~/fast`, `~/hdd`, `~/nas`, `~/datasets`）と `IMAGE`（`default` / `desktop`）・`HAS_GPU_POWER_LIMITS` を動的に反映できる
   - `mlgate_core` の公開インターフェース・ポート定義・`HttpxProxmoxHypervisor` の呼び出し契約に変更は不要（コアとアダプタの境界を維持）
3. **上書き方針**: VM 起動時に毎回最新状態へ原子的更新し、ファイル末尾に「このファイルは VM 起動時に ml-gate により自動生成されます」と明記する
4. **記載内容**:
   - ヘッダ（ユーザー名・イメージ種別）
   - `[1]` ホーム直下のディレクトリとデータの寿命（`~`, `~/fast`, `~/hdd`, `~/nas`, `~/datasets` の実状態と `/shutdown`・`/clone`・`/destroy` での挙動、シンプロビジョニングと `~/nas` 推奨の注意）
   - `[2]` VM の環境と注意事項（Debian 13、`sudo`/`apt`/`Docker`/`sudo reboot`、プリインストールツール、`desktop` 時は GUI・`/desktop` 案内、`HAS_GPU_POWER_LIMITS=1` 時は GPU 電力制限の注意）
   - `[3]` よく使う Discord コマンド（`/status mine`, `/shutdown`, `/start`, `/extend`, `/clone`, `/destroy`、および `desktop` 時は `/desktop`）
   - `[4]` 詳細ガイド URL（`docs/user-guide.md`）と自動生成フッター

### テスト観点（`tests/provision/test_node_onboard.py`）

- 実 `bash` で `mlgate-guest-init.sh` から抽出した `write_home_guide()` を実行し、以下を検証する（静的ファイル文字列 grep や偽 OS シミュレーションにせず、実スクリプト実行の振る舞いを検証）：
  1. `default` イメージ・`fast` マウントあり・`hdd` なし・SMB マウント済み・GPU 電力制限なしのケース：`~/README.txt` が mode `0644` で生成され、一時ファイルが残らず、ディレクトリ状態（`fast` 利用可能 / `hdd` なし / `nas`・`datasets` 利用可能）が反映され、`desktop` 専用案内・電力制限適用中警告は出ないこと
  2. `desktop` イメージ・`fast` なし・`hdd` マウントあり・SMB 未マウントだが設定済み・GPU 電力制限ありのケース：既存の `~/README.txt` を冪等に上書き更新し、`desktop` 向け案内（`/desktop`）と GPU 電力制限の注意、およびマウント状態の変化（`fast` なし / `hdd` 利用可能 / `nas`・`datasets` 自動マウント設定済み）が反映されること
  3. 既存テスト `test_guest_init_script_fits_proxmox_qga_file_write_limit`（60 KiB 上限）および `test_shell_scripts_pass_bash_syntax_check`（`bash -n`）が引き続き通ること

### リスクと対策

- QGA `/agent/file-write` の 60 KiB 上限超過 → 既存テストで自動検査（想定サイズ ~12 KiB で十分な余裕あり）
- ヒアドキュメント内の意図しない変数展開・コマンド置換 → 静的部分はクォート付きヒアドキュメント（`<<'EOF'`）または `printf` を使い、意図しない展開を構造的に防ぐ
- 一時ファイルの残留 → 同一ディレクトリ内 `mktemp` で作成し、`mv -f` 失敗時も `rm -f` する

## 段階 2〜5: 実装・自己レビュー・ドキュメント同期の記録

- **段階 2（テスト実装）**: `tests/provision/test_node_onboard.py` の `TestExecutableGuestScripts` に `test_guest_init_write_home_guide_reflects_mounts_image_and_idempotency` を追加し、実装前に失敗（red）することを確認
- **段階 3（機能実装）**: `provision/node_onboard/mlgate-guest-init.sh` に `write_home_guide()` を追加し、すべてのマウント処理完了後に `~/README.txt` を原子的に生成・置換するように実装
- **段階 4（自己レビュー・リファクタリング）**:
  - **発見・修正した不具合**: `printf '--------...\n'` が bash 組み込み `printf` にオプションと誤認されて stderr に `invalid option` を出し区切り線が欠落していた（かつ `if ! { ... }` 内で `set -e` が効かなかった）。静的な見出し・区切り線を `cat <<'EOF'` に改め、サブシェル `( set -euo pipefail; ... )` で途中失敗を確実に検知するよう修正し、テストにも `assert proc.stderr == ""` を追加した
  - コマンド表のインデント位置を全行で揃え、端末表示の視認性を改善
  - `mlgate-guest-init.sh` のサイズを確認（約 14.6 KiB ≪ QGA `file-write` 上限 60 KiB）
- **段階 5（ドキュメント同期）**: `specs/03_vm_templates.md`、`docs/user-guide.md`、`CHANGELOG.md` に `~/README.txt` 自動配置の記述を追記
- **ユーザーフィードバック反映**: さらに半分の 10〜12 行に圧縮し、各ディレクトリの役割・寿命・利用可否（1 行 1 項目）、最小限の注意事項（`~/nas` 保存・`sudo`/Docker/`reboot`・必要時のみ `/desktop` と GPU 電力制限）、`#ml-readme`・`docs/user-guide.md` への誘導に絞った
