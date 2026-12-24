# 2026-12-24: ベースイメージ（VM テンプレート）の定期リビルドとパッケージ最新化

## 目的

各 Proxmox VE ノード上の Debian 13 (Trixie) ゲスト VM テンプレート（`default` / `desktop`、NVIDIA / AMD）を定期的に作り直し、最新の Debian Cloud Image・`trixie-security` / `trixie-updates` のセキュリティパッチ・最新パッケージ（Docker / GPU ドライバ / `uv` / ゲストスクリプト等）が常に新規 VM へ適用されるようにする。

## 設計判断とトレードオフ

1. **ZFS Linked Clone 下での無停止世代ローテーション（予約 VMID 帯 `9000..9099`）**
   - **課題**: 既存 VM は `qm clone <tpl_vmid> --full 0` の ZFS Linked Clone で作成されるため、参照が残るテンプレートは `qm destroy` できない（`dataset has dependent clones`）。また固定 VMID を消してから作り直すとビルド中（10〜30 分）の `/request` が失敗し、ビルド失敗時のロールバックもできない。
   - **採用方式**: 予約 VMID 帯 `9000..9099` の未使用 VMID へ新世代テンプレート（名前 `tpl-debian-<image>-<vendor>-<YYYYMMDD-HHMMSS>`）を先に完全構築し、全対象テンプレートのビルド成功後に短時間ロック内でノードのアクティブ VMID マッピングと `nodes.templates_rev` を原子的に切り替える。切替後に `zfs list -H -o origin` で依存クローンが 0 件の旧管理テンプレート（`tpl-debian-*`）のみ自動 GC する。
   - **既存オンボードノードとの互換**: アクティブ VMID マッピング未設定のノードは従来どおり既定 VMID（`9001` / `9002` / `9011` / `9012`）へフォールバックする。SQLite スキーマ変更は不要（既存の `nodes.templates_rev` と `bot_state` を使用）。
   - **却下した代替案**:
     - Full Clone 化：`/request` の起動速度（十数秒目標）と `local-zfs` 容量を大きく悪化させるため却下。
     - 同一 VMID での上書き置換：依存クローン存在時に失敗し、ビルド中の無停止性・失敗時安全性も担保できないため却下。
2. **長時間リビルド時の `mutation_lock` 非占有**
   - 10〜30 分かかる SSH / `virt-customize` を `mutation_lock` 内で実行すると、Discord コマンド・1 分周期タスク・5 分 git 同期・1 時間バックアップがすべて停止する。
   - **採用方式**: コア層ユースケースに `state_lock`（任意）を注入し、「① 計画読み取り（短時間ロック）→ ② ビルド（ロック外）→ ③ DB 切替（短時間ロック）→ ④ 旧世代 GC（ロック外）」の 4 フェーズで実行する。`SchedulerLoop` でも `1h` とは独立した `templates` ティッカーと専用多重実行防止ロックを持つ。
3. **ベースイメージ鮮度とセキュリティパッチ適用**
   - `ensure_templates` の既存キャッシュ流用だけでなく、リビルド時は Debian 公式 `SHA512SUMS` で最新 Cloud Image を検証・原子的置換する。
   - `virt-customize` スクリプト内で `apt-get dist-upgrade`（非対話・既存設定保持）を実行し、カーネル・`trixie-security` パッチを適用した上で NVIDIA DKMS モジュールを最新カーネル向けにビルドし、末尾で `apt-get autoremove -y --purge` + `apt-get clean` を行う。
4. **スケジュール既定値と環境隔離**
   - `config/<env>.toml` に `[templates]`（`auto_rebuild_enabled`, `rebuild_hour_utc`）を追加し、`prod.toml` のみ `auto_rebuild_enabled = true`・`rebuild_hour_utc = 19`（JST 04:00 台）、`dev.toml` / `test.toml` は `false` とする（`git.self_update_enabled` と同じ隔離方針）。
   - 間隔は `/config` の `templates.rebuild_interval`（既定 `"7d"`、`global` / `node` スコープ、`"0"` で無効化可能）で実行時調整可能にする。
   - 失敗時は 23 時間クールダウン（`min(interval_s, 82800)`）を設け、同一時間帯や毎時の連続リトライ嵐を防ぎつつ翌日同時間帯に自動再試行する。

## 段階 1: 計画

### 公開インターフェース

1. **`src/mlgate_core/types.py`**
   - `CoreConfig`: `templates_auto_rebuild_enabled: bool = False`, `templates_rebuild_hour_utc: int | None = 19`
   - `BuiltTemplateInfo(vmid, name, image, vendor)`
   - `TemplateRebuildOutcome(revision, active_vmids, built_templates)`
   - `TemplateCleanupOutcome(removed_vmids, retained_vmids)`
   - `RebuildNodeTemplatesResult(node, revision, active_vmids, built_templates, removed_vmids, retained_vmids, cleanup_error, error)`
   - `PeriodicTemplateRebuildResult(checked_nodes, due_nodes, rebuilt, failed)`
2. **`src/mlgate_core/ports.py`**
   - `NodeProvisioner.rebuild_templates(node, node_def, gpu_types, *, active_vmids, revision) -> TemplateRebuildOutcome`
   - `NodeProvisioner.cleanup_unused_templates(node, *, active_vmids) -> TemplateCleanupOutcome`
3. **`src/mlgate_core/validation.py`**
   - `CONFIG_SPECS["templates.rebuild_interval"]`（default `"7d"`, scopes `{"global", "node"}`, `duration_or_zero`）
4. **`src/mlgate_core/scheduler.py`**
   - `template_slot_key(image: VmImage, vendor: str) -> str`
   - `resolve_template_vmid(image, flavor, gpu_types, *, active_vmids=None) -> int`
   - `is_template_rebuild_due(node, now, *, interval_s, rebuild_hour_utc, last_failed_at=None, retry_cooldown_s=82800) -> bool`
5. **`src/mlgate_core/usecases/`**
   - `_common.py`: `load_node_template_vmids`, `save_node_template_vmids`, `node_template_vmids_state_key`, `node_template_rebuild_failed_at_key`
   - `vms.py`: `request_vm` / `dispatch_queue` で `load_node_template_vmids` を `resolve_template_vmid` へ渡す
   - `nodes.py`: `onboard_node` 成功時に `templates_rev` を記録；`rebuild_node_templates(node_name, *, registry, provisioner, notifier, clock, config=None, state_lock=None) -> RebuildNodeTemplatesResult`
   - `periodic.py`: `run_template_rebuild_tasks(*, registry, provisioner, notifier, clock, config=None, force=False, state_lock=None) -> PeriodicTemplateRebuildResult`
6. **`src/mlgate_core/render.py`**
   - `render_template_rebuild_result(result: RebuildNodeTemplatesResult, *, env_tag: str = "") -> DiscordMessage`
7. **`provision/node_onboard/templates.py` & `onboard.py`**
   - 純粋ヘルパー: `format_template_revision_tag`, `render_generation_template_name`, `parse_qm_list_vmids`, `allocate_template_vmid`, `find_template_vmids_with_clones`, `is_managed_template_config`, `parse_sha512sums_entry`
   - 実行関数: `rebuild_templates`, `cleanup_unused_templates`、`_render_customize_script` に `dist-upgrade` と `autoremove --purge` 追加、`SHA512SUMS` 検証付きベースイメージ更新
   - `ProxmoxNodeProvisioner.rebuild_templates` / `cleanup_unused_templates`
8. **`src/mlgate_adapters/`**
   - `config.py`: `TemplatesConfig(auto_rebuild_enabled=False, rebuild_hour_utc=19)` と `AppSettings.templates`
   - `runtime.py`: `build_core_config` へ接続
   - `daemon.py`: `TickKind` に `"templates"` 追加、`SchedulerLoop` に独立ティッカー（`auto_rebuild_enabled` 時のみ自動実行・`mutation_lock` をビルド中解放・多重起動防止ロック）
   - `cli/app.py`: `mlgatectl node rebuild-templates [<node> | --all]`、`mlgatectl tick templates [--force]`

### 実装ステップ

1. テスト実装（`tests/provision/test_node_onboard.py`, `tests/mlgate_core/`, `tests/mlgate_adapters/`）→ red 確認
2. 機能実装（`mlgate_core` → `provision/node_onboard` → `mlgate_adapters` → `config/*.toml`）→ `just run` green
3. リファクタリングと自己レビュー（`git diff main...HEAD` 精査、設計境界・カプセル化・エラーパス確認）
4. ドキュメント同期（`specs/03_vm_templates.md`, `docs/operator-setup.md`, `CHANGELOG.md`, 記録ファイル）→ 最終 `just run`
5. コミットと PR 作成

### テスト観点

- **純粋ロジック (`provision/node_onboard`)**:
  - `allocate_template_vmid`: 既定 VMID 空き時の優先再利用、使用中時の `9020..9099` 採番、予約帯枯渇時の `StateError`
  - `find_template_vmids_with_clones`: `zfs list -H -o origin` 出力から `base-<vmid>-disk-` 参照を正確に抽出し、`-` や非テンプレート origin を無視
  - `parse_qm_list_vmids`, `is_managed_template_config`, `render_generation_template_name`（63 文字以内・DNS ラベル安全）, `parse_sha512sums_entry`
- **コア (`mlgate_core`)**:
  - `resolve_template_vmid`: `active_vmids` 優先と既定 VMID フォールバック
  - `is_template_rebuild_due`: ノード状態、`interval=0` 無効、UTC 時間帯フィルタ、未設定 `templates_rev`（初回対象）、経過時間判定、失敗クールダウン、不正 `templates_rev` 文字列への耐性
  - `CONFIG_SPECS["templates.rebuild_interval"]`: `global` / `node` 許可、`flavor` 拒否、`"0"` 許可
  - `rebuild_node_templates`: 正常切替・`templates_rev` 更新・後続 `request_vm` が新 VMID を使うこと・GC 呼び出し・GC 失敗時の非致命扱い・ビルド失敗時の旧 VMID 維持＆`#ml-admin`/`#ml-alerts` 通知・ビルド中にノードが `retiring` になった場合の安全スキップ・ビルド中は `state_lock` を保持しないこと
  - `run_template_rebuild_tasks`: due ノードのみ順次処理・1 ノード失敗時の他ノード分離・`force=True`
  - `render_template_rebuild_result`: 成功（GC 削除・保持含む）／失敗／`env_tag`
- **アダプタ (`mlgate_adapters`)**:
  - `config.py`: `TemplatesConfig` の既定値・`rebuild_hour_utc` 範囲検証（0..23 / None）
  - `daemon.py`: `SchedulerLoop.run_once("templates")` がビルド中に `mutation_lock` を解放すること、自動ティッカーが `auto_rebuild_enabled=False` 時にスキップし `True` 時に実行すること
  - `cli/app.py`: `mlgatectl node rebuild-templates <node>` / `--all` / `mlgatectl tick templates` の契約と管理者権限チェック

### リスクと対策

- 稼働中ノードでの `virt-customize` メモリ負荷：深夜時間帯（JST 04:00）既定・1 ノードずつ順次実行・GPU スモークテストなし。
- 予約 VMID 枯渇：ビルド前後に未参照旧テンプレートを自動 GC し、枯渇時は既存テンプレートを壊さず明示エラー通知。
- `mlgate_core` の層境界：標準ライブラリのみ使用し、`tests/test_layers.py` で検証。

## 段階 2〜5 の実施結果・自己レビュー

- **段階 2（テスト実装）**:
  - `tests/provision/test_node_onboard.py`, `tests/mlgate_core/{conftest,test_scheduler,test_validation,test_pve_install_and_nodes,test_periodic,test_render}.py`, `tests/mlgate_adapters/{test_config,daemon/test_daemon,cli/test_cli}.py` に仕様テストを先行追加し、期待どおりの失敗（red）を確認。
- **段階 3（機能実装）**:
  - コア層（`types.py`, `ports.py`, `validation.py`, `scheduler.py`, `render.py`, `usecases/{_common,vms,nodes,periodic,__init__}.py`）、プロビジョニング層（`provision/node_onboard/{templates,onboard,__init__}.py`）、アダプタ層（`config.py`, `runtime.py`, `daemon.py`, `cli/app.py`, `config/{dev,test,prod}.toml`）を実装。
  - テスト実装時のタイポ 2 箇所（`test_cli.py` の `harness.runtime.provisioner` 参照、`test_node_onboard.py` の `SHA512SUMS` リテラル連結）と `tests/mlgate_adapters/http_install/test_http_install_server.py` の `_FakeProvisioner` の Protocol 追従を修正し、`just run`（pre-commit / pytest 460 passed / pyright 0 errors）を通過。
- **段階 4（リファクタリング・自己レビュー）**:
  - `git diff HEAD` を通しで精査し、以下の 4 点を改善：
    1. `run_template_rebuild_tasks` で複数ノード順次処理中に後続ノードが `retiring` / 削除された場合、`NotFoundError | StateError` で全体停止せず安全にスキップして残ノードを継続するよう修正（テスト追加済み）。
    2. `rebuild_node_templates` でビルド中にノードが `retiring` になり切替中止した場合、作りかけの未使用世代テンプレートを best-effort で即座に GC するよう追加。
    3. `onboard_node` の `NodeDef` フォールバック生成を `_node_def_for_node` へ統合し、再オンボード成功時は古い回転 VMID キャッシュをクリアして既定 VMID と整合させるよう修正。
    4. `scheduler.py` の `parse_iso_utc` を `periodic.py` と共有して ISO-8601 パースの重複を解消し、`templates.py` に `SHA512SUMS` 取得失敗時の警告ログを追加。
- **段階 5（ドキュメント）**:
  - `specs/03_vm_templates.md` §5、`docs/operator-setup.md`、`CHANGELOG.md`、本記録ファイルを現状コードと同期。
