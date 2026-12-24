# テストスイートの棚卸し・非本質テストの排除とリファクタリング

作成日: 2026-12-24  
ブランチ: `refactor/2026-12-24/prune-non-substantive-tests`  
worktree: `.agents/worktrees/prune-non-substantive-tests`

## 段階 1: 計画

### 背景と問題意識

`tests/` 配下は 36 ファイル・21,073 行（575 テスト）に達しているが、本質的な振る舞い・不変条件を検証するもの以外に、以下の「検証になっていないテスト」が多数混在している。

1. **静的ファイルの文言ミラー / grep テスト（change-detector）**
   - Dockerfile・`compose.*.yaml`・`smb.conf`・Terraform・`justfile`・`.j2`・シェルスクリプト・`alerts/*.yml`・`config/*.toml`・`machines.yaml` の実値リテラルをそのまま assert しているテスト。
   - 実行動作を検証しておらず、設定変更のたびに二重メンテを強いるだけ。
2. **外部 OS・CLI ツールの動作をテスト内で勝手に仮定・シミュレートするテスト（Fake-OS / Fake-Tool Theater）**
   - `tests/provision/test_node_onboard.py` の `FakeSshRunner`（240 行の偽 Proxmox OS: `qm`/`zpool`/`lvs`/`dpkg`/`apt`/`modinfo`/`systemctl reboot` を勝手にシミュレートし、自分の仮定どおりに出た文字列を assert）。
   - `tests/test_install_sh.py` の偽 `apt-get` / `uv` / `tailscale` / `systemctl` / `showmount` / `mountpoint` / `stat` / `restic` / `sftp` / `mlgatectl` による偽 OS インストール劇。
   - `tests/mlgate_adapters/ssh/test_key_inspector.py` の `subprocess.run` モックによる `ssh-keygen` 出力の自作追試（本物の `ssh-keygen` が同じテストファイルで実行可能にもかかわらず）。
   - `tests/mlgate_core/conftest.py` の `FakeRegistry`（460 行の手書き dict 版 SQLite モック。`AGENTS.md` / `testing-strategy` の「SQLite は実 SQLite を使う」方針にも反し、`SqliteRegistry` の制約・挙動と乖離するリスクがある）。
   - `FakeNotifier` の中で `#ml-general` フォールバック通知を自作し、`test_periodic.py` でその自作結果を assert している循環検証。
3. **重複・過剰なアダプタ経由コア再演 / トートロジー**
   - `tests/mlgate_adapters/discord/test_discord.py`（1,058 行）および `tests/mlgate_adapters/cli/test_cli.py`（984 行）で、コアユースケース全コマンドを偽 Discord Interaction / 全 Fake 群経由で網羅再演している部分。
   - `tests/mlgate_core/test_render.py` の 45 関数に対して 1 単語ずつ `"復元" in ...` を並べるカバレッジ稼ぎ。
   - `tests/mlgate_adapters/daemon/test_daemon.py` の stdlib `argparse` 追試や fake factory/runner を渡して呼ばれたことだけ見るトートロジー、`tests/mlgate_adapters/proxmox/test_proxmox_client.py` の `Hypervisor` Protocol 追試（pyright が静的検査済み）。

### 対象別の実施方針

| 対象 | 処置 | 残す本質的検証 |
| --- | --- | --- |
| `tests/test_tailscale_proxy_compose.py` | 削除 | なし（静的 YAML/Dockerfile/justfile grep のみ） |
| `tests/e2e/test_e2e_structure.py` | 削除 | `e2e/machines.test.yaml` のスキーマ・本番 IP 隔離は `test_config.py` に統合 |
| `tests/provision/test_iso_and_smb.py` | 削除 | `machines.yaml` のスキーマ検証は `test_config.py` に既存 |
| `tests/test_install_sh.py` | 大幅削減（偽バイナリ全廃） | `bash -n`、`render alertmanager` の YAML 生成・環境変数リテラル読込、`keys`/`env` の実 `ssh-keygen`・`0600`・非上書き冪等性、`discord` プロファイル切替の `pending` 拒否・symlink・実 SQLite `status_messages` クリア |
| `tests/provision/test_node_onboard.py` | 大幅削減（`FakeSshRunner`・grep テスト全廃） | 純粋ロジック（`check_safe_extra_disk` / `parse_rpool_devices` / VFIO & `gpu_unlock` 選定・cmdline マージ / `validate_node_inventory` / `select_required_templates`）と、実スクリプト実行（`bash -n`、JSON stdin heredoc、`mlgate-gpu-power-limit` の異種 GPU マッチ・ドリフト・改ざん検知） |
| `tests/provision/test_tailscale_proxy_ctl.py` | スリム化 | Linux IFNAMSIZ `<= 15` 制約、`run_up` の URL 抽出/タイムアウト非出力/`0600` 書き出し、`run_wg_toggle` の macOS bash4/PATH 解決と未設定エラー |
| `tests/provision/test_smb_updater.py` | スリム化 | ステートマシン（初回 baseline・failed SHA スキップ・無関係 diff スキップ・CI 待ち・更新・ヘルスチェック失敗/ビルド失敗ロールバック）・`UpdaterConfig.from_env`・`GitHubCiChecker` |
| `tests/mlgate_core/conftest.py` & `tests/mlgate_core/test_*.py` | `FakeRegistry` 廃止 → 実 `SqliteRegistry` 移行、`FakeNotifier` の循環フォールバック除去 | 全コアテストを実 SQLite 上で実行。`test_render.py` は文字数上限・コードフェンス非分断・メンション抑止・シークレット非漏洩・`custom_id` 契約に集中。`test_machines.py` / `test_validation.py` の実値リテラルミラーを除去 |
| `tests/mlgate_adapters/test_config.py` | リテラルミラー削減 | シークレット TOML 拒否・`SecretStr` 非漏洩・`prod` 必須チェック・ネスト上書き・`extra="forbid"`・`.env` 優先順位・実 `config/*.toml` & `machines.yaml` & `e2e/machines.test.yaml` のスキーマと本番 IP 隔離 |
| `tests/mlgate_adapters/ssh/test_key_inspector.py` | 偽 `ssh-keygen` 成功テスト削除 | 実 `ssh-keygen` で ed25519（コメントあり）・RSA（コメントなし）・不正鍵を検証＋subprocess 前入力拒否・タイムアウト/バイナリ不在エラー |
| `tests/mlgate_adapters/discord/test_discord.py` | 大幅スリム化 | `actor_from_interaction`、`to_discord_kwargs`、`ConfirmView` の本人制限/タイムアウト、`StatusBoardView`/`StatusBoardDetailSelect` 永続・再起動復元、`MlgateDiscordBot` の `on_ready` 1 回 sync・`on_message` 雑談削除、代表コマンドの権限/DM フォールバック/Modal プリフィル |
| `tests/mlgate_adapters/cli/test_cli.py` | 大幅スリム化 | `prod` シミュレーション拒否、`Actor` 解決、破壊操作確認ガード（`--yes` / stdin y/n）、JSON エンベロープ＆終了コード、`check-config`/`check-tailscale` シークレット非漏洩、`mutation_lock` 取得、引数境界（`--key-file`・`--image raw` 拒否） |
| `tests/mlgate_adapters/daemon/test_daemon.py` | 不要 CLI トートロジー削除 | `SchedulerLoop`、`MlgateDaemon` ライフサイクル、同時実行直列化、`CrossProcessMutationLock`、設定エラー終了コード 2、asyncssh 警告回帰 |
| `tests/mlgate_adapters/proxmox/test_proxmox_client.py` | Protocol 追試・定数追試の整理 | `PveTokenStore`、`create_vm`/`start_vm`/`shutdown_vm`/`clone_vm`（失敗時ディスク復元含む）/`destroy_vm`/`configure_guest`/`enforce_gpu_power_limits` fail-closed/`get_node_vm_disks`/`probe_node_inventory` IOMMU 隔離検査 |
| `tests/mlgate_adapters/smb/test_smb_gateway.py` | 細かい Linux フラグ追試の整理 | ローカル `smb-users.json` 0600 永続化・冪等シークレット再利用・コマンド失敗時非書込・enable/disable/delete 状態遷移・コマンドインジェクション事前拒否・stdin シークレット渡し・`/srv/ml/datasets` 非破壊 |
| `tests/mlgate_adapters/notify/test_notifiers.py` | 開発用 console / 単純ルーティング削減 | `DiscordNotifier` / `MemoryNotifier` の DM ブロック非漏洩・`#ml-general` フォールバック・メンション抑止契約 |
| `tests/mlgate_adapters/prometheus/test_prometheus_client.py` | `TestV2AlertRulesYaml` 削除 | `HttpxMetricsClient` の target/storage 原子的書き出し・PromQL パース・`down_since_seconds`・`/` フォールバック・stale ルール削除・パストラバーサル拒否 |
| `tests/mlgate_adapters/git/test_git_adapters.py` | 重複バックアップテスト削除 | `LocalGitSource` と `GitSelfUpdater` の実ロジック（`test_backup.py` に `ResticBackupRunner` を集約） |
| `tests/mlgate_adapters/sqlite/test_registry.py` | v1 遺物テーブル名チェック削除 | 実 SQLite のスキーマ・制約・UID 非再利用・原子的ロック・スナップショット・並行性テストを維持 |
| `tests/test_layers.py`, `tests/test_agent_hooks.py`, `tests/e2e/test_scenarios.py`, `tests/mlgate_adapters/http_install/test_http_install_server.py`, `tests/mlgate_adapters/tailscale/test_tailscale_client.py` | 原則維持 | いずれも本質的・実態のある検証 |

### 段階の省略判断

- 振る舞いを変えないテストリファクタリングのため、`solo-dev-cycle` の段階 2（red テスト先行）は省略し、段階 3（テスト書き換え・削除）→ 段階 4（自己レビュー＆整理）→ 段階 5（ドキュメント同期）の順で進める。
- 公開インターフェース（`src/`・`provision/`）への変更は原則行わない（実 SQLite 移行で真の不具合が見つかった場合のみ個別判断し記録する）。

### 検証条件

- worktree 内で `just run`（`pre-commit` / `pytest --cov` / `pyright`）が全パスすること。
- 削除・変更した全行が上記方針にトレースできること。

## 段階 3: 実装・リファクタリング結果

- **削除した静的ミラー専用ファイル（3 ファイル / -783 行）**:
  - `tests/test_tailscale_proxy_compose.py`
  - `tests/e2e/test_e2e_structure.py`（`e2e/machines.test.yaml` のスキーマ＆本番 IP 隔離は `tests/mlgate_adapters/test_config.py` に統合）
  - `tests/provision/test_iso_and_smb.py`
- **実 SQLite 化・循環モック排除（`tests/mlgate_core/`）**:
  - `tests/mlgate_core/conftest.py` から 460 行の手書き `FakeRegistry` と未使用の `nodes` フィクスチャを削除し、`SqliteRegistry(":memory:")` を `registry` フィクスチャとして全コアテストと `test_discord.py` に適用。
  - `FakeNotifier` の `#ml-general` フォールバック自作を削除し、`test_periodic.py` ではコアが `Notification(destination="dm:d-bob", kind="expired_shutdown", fallback_on_dm_block=True, fallback_discord_id="d-bob")` を発行した事実自体を検証するように是正。
  - `test_render.py` の 45 関数への単語一致ダンプを排除し、Discord 文字数上限・コードフェンス整合・メンション抑止・`dm_blocked=False` 時のシークレット非漏洩・`custom_id` 契約に集中。
- **偽 OS・偽バイナリ劇の排除（`tests/provision/`, `tests/test_install_sh.py`）**:
  - `tests/provision/test_node_onboard.py` から 240 行の偽 Proxmox OS (`FakeSshRunner`) とそれに依存するテスト、およびゲストスクリプトの文字列 grep テストを削除し、純粋安全ロジック（`check_safe_extra_disk` / VFIO / `gpu_unlock` / `validate_node_inventory` / `select_required_templates`）と実スクリプト実行に絞った（2,001 行 → 768 行）。
  - `tests/test_install_sh.py` から全偽バイナリ (`fake-bin` / `fake-sudo`) と `TestProvisionTemplates` の `.j2` grep を排除し、実 `ssh-keygen`・実 SQLite・実 YAML パース・シェル非展開検証に絞った（1,009 行 → 190 行）。
  - `tests/provision/test_tailscale_proxy_ctl.py` と `tests/provision/test_smb_updater.py` の冗長追試を削除。
- **アダプタテストの境界契約化（`tests/mlgate_adapters/`）**:
  - `test_key_inspector.py`: `subprocess.run` モックの成功追試を削除し、実 `ssh-keygen` で ed25519（コメント有）と RSA 3072（コメント無）と不正鍵を検証。
  - `test_config.py`: `dev`/`test`/`prod` TOML の 75+ 個のリテラル追試（本番 IP 含む）を削除し、シークレット隔離・`prod` 必須要件・ネスト上書き・`.env` 優先順位・宣言ファイルのスキーマ＆本番 IP 隔離に集約。
  - `test_cli.py`（984 → 449 行）および `test_discord.py`（1,058 → 614 行）: コア全コマンドの重複再演を排除し、各アダプタ固有の境界・権限・ロック・確認ガード・永続 View に集約。
  - `test_daemon.py` / `test_notifiers.py` / `test_prometheus_client.py` / `test_proxmox_client.py` / `test_smb_gateway.py` / `test_git_adapters.py` / `test_registry.py` からトートロジー・重複・v1 遺物・過剰な CLI フラグ追試を削除。

## 段階 4: 自己レビュー

- `git diff HEAD` および `git status` を確認。
- 確認事項:
  - 設計境界: `src/mlgate_core/` は未変更、`tests/test_layers.py` 通過。
  - 本番隔離: `tests/mlgate_adapters/test_config.py` の本番 IP 追試を排除し、`e2e/machines.test.yaml`・`config/test.toml` が `192.168.200.0/22` に重ならないことを検証。
  - 発見した片付け漏れ: `tests/mlgate_core/conftest.py` の未使用 `nodes` フィクスチャと `CHANGELOG.md` の削除済み `tests/test_tailscale_proxy_compose.py` 参照を修正。
  - `origin/main` に PR #27 (`fix(proxmox): use PCI resource mappings for API-token GPU passthrough`) が先行マージされたことを確認。コミット後に `merge-main` 手順で取り込む。

## 段階 5: ドキュメント同期

- `.agents/skills/testing-strategy/SKILL.md`: 静的ミラー / 偽 OS 仮定 / アダプタ重複再演を「書かない」に追記し、循環 Fake 禁止と実バイナリ優先を「モック方針」に追記。
- `memory/feedback_substantive_tests.md` を追加し、`memory/MEMORY.md` にリンクを追記。
- `CHANGELOG.md` の削除済みテストファイル参照を更新。
