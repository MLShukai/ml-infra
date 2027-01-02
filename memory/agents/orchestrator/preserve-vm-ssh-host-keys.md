# VM 再起動時の SSH ホスト鍵（fingerprint）維持

## 段階 1: 計画

### 原因分析
- Proxmox VE の Cloud-Init (`PVE::QemuServer::Cloudinit::nocloud_gen_metadata`) は、`user-data` と `network-config` の SHA-1 ハッシュから `instance-id` を動的生成する。
- `/rename`・停止中 VM への `/key add|remove`・Proxmox 側の Cloud-Init ドライブ再生成などで `instance-id` が変化すると、次回起動時に `cloud-init` の `cc_ssh` モジュール（`per-instance`）が再実行される。
- Debian 13 Cloud Image の既定は `ssh_deletekeys: true` であり、`/etc/cloud/cloud.cfg.d/99-mlgate-cloud.cfg` に上書きが無いため、既存の `/etc/ssh/ssh_host_*key*` が削除・再生成されて SSH の `REMOTE HOST IDENTIFICATION HAS CHANGED!` が発生する。

### 設計方針
1. `provision/node_onboard/scripts.py` (`render_cloud_init_disable_default_user`):
   - `99-mlgate-cloud.cfg` に `ssh_deletekeys: false` を追加する。
   - テンプレートビルド時は `rm -f /etc/ssh/ssh_host_*` で鍵を削除しているため、`/request` 後の初回起動では `cc_ssh` が存在しない鍵のみを新規生成し、VM 固有のホスト鍵が生成される。
   - 2 回目以降の起動で `instance-id` が変わっても既存鍵は削除・再生成されない。
2. `provision/node_onboard/mlgate-guest-init.sh`:
   - 冪等関数 `ensure_preserve_ssh_hostkeys()` を追加し、`${MLGATE_CLOUD_CFG_DIR:-/etc/cloud/cloud.cfg.d}` が存在する場合に `99-mlgate-ssh-hostkeys.cfg`（`#cloud-config` + `ssh_deletekeys: false`、mode `0644`）を原子的に配置する（内容・パーミッションが一致していれば書き換えない）。
   - `HttpxProxmoxHypervisor.configure_guest` が `/start`・`/restart`・ノード再起動自動復旧のたびに最新版を QGA `file-write` で同期実行するため、旧テンプレートから作成済みの既存 VM にも自動的に適用される。
   - `/clone` 後の初回 `/start` は引き続き `REGENERATE_IDENTITY=1` で明示的に `/etc/ssh/ssh_host_*` を削除・`ssh-keygen -A` で再生成するため、クローン VM 固有鍵の保証は維持される。
3. `e2e/provision-cluster.sh`:
   - 結合試験テンプレートの `99-mlgate-cloud.cfg` にも `ssh_deletekeys: false` を追加し本番と揃える。
4. ドキュメント同期:
   - `specs/03_vm_templates.md`, `CHANGELOG.md`, `docs/user-guide.md`。

### テスト観点
- `render_cloud_init_disable_default_user()` が `ssh_deletekeys: false` を含むこと。
- `mlgate-guest-init.sh` の `ensure_preserve_ssh_hostkeys()` が実 `bash` で以下を満たすこと:
  - 未配置の `cloud.cfg.d` に `99-mlgate-ssh-hostkeys.cfg`（`#cloud-config`・`ssh_deletekeys: false`・mode `0644`・一時ファイル残存なし）を作成。
  - 再実行時に内容・mode が一致していれば書き換えず（inode 不変）冪等に完了。
  - 内容や mode がずれている場合は期待値へ修復。
  - 対象ディレクトリが存在しない場合はエラーにせず no-op。
- 既存の `test_guest_init_script_fits_proxmox_qga_file_write_limit` と bash 構文チェックを満たすこと。

## 段階 2〜5: 実施結果・自己レビュー
- 段階 2（テスト実装）: `tests/provision/test_node_onboard.py` に `test_guest_init_ensure_preserve_ssh_hostkeys_is_idempotent` と `render_cloud_init_disable_default_user()` の `ssh_deletekeys: false` 検証を追加し、期待どおり red を確認。
- 段階 3（機能実装）: `provision/node_onboard/scripts.py`, `provision/node_onboard/mlgate-guest-init.sh`, `e2e/provision-cluster.sh` を更新し、`just run`（pre-commit・679 passed・pyright 0 errors）通過。
- 段階 4（自己レビュー）: `git diff` を通しで確認。仕様準拠・初回 `/request` での固有鍵生成・`/clone` 初回 `/start` での明示再生成・既存 VM への自動適用・QGA 60 KiB 制限・設計境界いずれも問題なし。整理点なし。
- 段階 5（ドキュメント）: `specs/03_vm_templates.md`, `docs/user-guide.md`, `CHANGELOG.md` を同期し、再度 `just run` で検証。
