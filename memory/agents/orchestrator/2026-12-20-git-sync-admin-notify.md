# タスク記録: `#ml-admin` git `main` 追従通知・自動更新バグ修正・起動完了通知

日付: 2026-12-20
ブランチ: `feature/2026-12-20/git-sync-admin-notify`
方式: `solo-dev-cycle`（1. 計画 → 2. テスト実装 → 3. 機能実装 → 4. リファクタリング → 5. ドキュメント）

---

## 段階 1: 計画

### 背景と課題

1. **`#ml-admin` の git 追従通知の不足**
   - 現行 `run_5m_tasks` は `prev_sha != git_state.commit_sha` で `sync_machines_from_yaml` を呼ぶが、`alerts/` が空でないため毎回 `🔄 machines.yaml 同期結果: - Prometheus アラートルールを同期しました` だけが投稿され、どのブランチのどのコミットに追従したかが分からない。
2. **`GitSelfUpdater` のスキップ・再起動前通知バグ**
   - 本番では `LocalGitSource.fetch_and_check()` が先に `git pull --ff-only` で `/etc/ml-gate/ml-infra` の `HEAD` を進めるため、直後に呼ばれる `GitSelfUpdater.check_and_update()` が `old_sha == commit_sha` と判定して毎回 `skipped=True` になる。
   - さらに `systemctl restart ml-gate.service` で自身のプロセスが停止するため、その後に `run_5m_tasks` が行う `last_updated_commit` 保存と `#ml-admin` 通知が実行されない。逆に `restart_service=False` やテストでは `GitSelfUpdater` と `run_5m_tasks` の二重通知になる構造がある。
3. **`ml-gate` 起動完了通知の不足**
   - 再起動後（および通常起動時）に新コミットで立ち上がったことを `#ml-admin` で確認できない。

### 公開インターフェース（シグネチャ・データ型）

1. **`src/mlgate_core/types.py`**
   - `GitSyncState`:
     - 追加フィールド（後方互換デフォルト付き）: `branch: str = "main"`, `commit_subject: str | None = None`
   - `UpdateResult`:
     - 追加フィールド（後方互換デフォルト付き）: `notified: bool = False`
2. **`src/mlgate_core/render.py`**
   - 新規純粋関数:
     ```python
     def render_git_sync_admin(
         *,
         branch: str,
         old_sha: str | None,
         new_sha: str,
         commit_subject: str | None = None,
         sync_result: SyncMachinesResult | None = None,
         readme_sync: ReadmeSyncResult | None = None,
         ci_passed: bool | None = None,
         env_tag: str = "",
     ) -> DiscordMessage: ...
     ```
   - 新規純粋関数:
     ```python
     def render_admin_startup(
         *,
         commit_sha: str | None = None,
         branch: str | None = None,
         commit_subject: str | None = None,
         env_name: str = "prod",
         env_tag: str = "",
     ) -> DiscordMessage: ...
     ```
   - 既存純粋関数の拡張:
     ```python
     def render_self_updated(
         new_sha: str | None,
         *,
         old_sha: str | None = None,
         env_tag: str = "",
     ) -> DiscordMessage: ...
     ```
3. **`src/mlgate_core/usecases/nodes.py`**
   - `sync_machines_from_yaml(..., notify_admin: bool = True)`（既定 `True` で単独呼び出し互換を維持、`run_5m_tasks` からは `notify_admin=False` を渡して統合通知に一本化）
4. **`src/mlgate_core/usecases/periodic.py`**
   - `run_5m_tasks`:
     - `sha_changed = prev_sha != git_state.commit_sha`
     - `alerts_changed = prev_alerts_hash != git_state.alerts_hash`
     - `alerts` は `alerts_changed` のときだけ `sync_machines_from_yaml` に渡し、無関係なコミットでの不要なアラート再同期と通知ノイズをなくす
     - `sync_readme_channel` 実行後、`sha_changed` または `sync_result` に実変更（`added` / `updated` / `retiring` / `alerts_synced`）があるときだけ `channel:admin` へ `kind="git_synced"` を 1 件送信（`render_git_sync_admin`）
     - `self_updater` 結果が `update_res.notified is True` なら重複通知を送らない
5. **`src/mlgate_adapters/git/source.py`**
   - `read_repo_head_info(repo_dir: Path, *, cmd_runner: CommandRunner | None = None) -> tuple[str | None, str | None]`: `(commit_sha, commit_subject)` を返すヘルパー
   - `LocalGitSource.fetch_and_check()` が `branch` と `commit_subject` を `GitSyncState` に格納する
6. **`src/mlgate_adapters/git/updater.py`**
   - `GitSelfUpdater.__init__` で起動時 SHA（`self._boot_sha`）を記録し、`check_and_update` は `self._boot_sha`（未取得時のみ `_current_sha()`）と `commit_sha` を比較することで、`LocalGitSource` が先に `git pull` 済みでもスキップされないようにする
   - `uv sync --frozen`・`run_migrations()`・`smoke_check()` 通過後、`systemctl restart` の**直前**に `last_updated_commit` 保存と `#ml-admin` 通知（`render_self_updated`）を完了する
   - 失敗・ロールバック時は `channel:admin` と `channel:alerts` に通知（`render_self_update_failed`）し、`notified=True`（`notifier` が設定されている場合）を返す
   - 更新成功時は `self._boot_sha = commit_sha` を更新し、`notified=(self._notifier is not None)` を返す
7. **`src/mlgate_adapters/discord/bot.py`**
   - `MlgateDiscordBot.on_ready()` で初回起動時のみ 1 回（再接続時は再送しない `self._startup_notified` ガード）、`channel:admin` へ `kind="bot_started"`（`render_admin_startup`）を送信する。送信失敗はログ警告に留め `on_ready()` を落とさない

### テスト観点

1. **純粋 render テスト (`tests/mlgate_core/test_render.py`)**
   - `render_git_sync_admin`: 初回同期 vs `old_sha -> new_sha` 追従、コミットタイトル、`machines.yaml` / `alerts/` / `#ml-readme` の差分内訳、CI 通過 / 待機 / 未設定、`env_tag` 付与
   - `render_self_updated`: `old_sha` あり・なし、`env_tag` 付与
   - `render_admin_startup`: `commit_sha` / `branch` / `commit_subject` あり・なし、`env_name` / `env_tag`
2. **定期処理テスト (`tests/mlgate_core/test_periodic.py`)**
   - `main` コミット追従時に `machines.yaml` や `alerts/` に変更がなくても `#ml-admin` に `kind="git_synced"` が 1 通送られ、SHA 遷移・コミットタイトル・CI 状態が含まれること
   - `alerts_hash` が変わっていないコミットでは `metrics.sync_alerts` が再実行されず、アラート同期行が出ないこと
   - 同一コミットでの 2 回目 5m 実行では `#ml-admin` へ再通知されないこと
   - `#ml-readme` が更新されたコミットでは統合メッセージに `#ml-readme` 更新内訳が含まれること
   - `self_updater` が `notified=True` を返したときは `run_5m_tasks` が二重通知しないこと
3. **Git アダプタテスト (`tests/mlgate_adapters/git/test_git_adapters.py`)**
   - `LocalGitSource.fetch_and_check()` が `branch` と `commit_subject` を取得すること
   - `LocalGitSource` が先に `HEAD` を `new_sha` へ進めた後でも、`GitSelfUpdater` が起動時 `boot_sha` との差分で更新を実行すること
   - `GitSelfUpdater` が `systemctl restart` の**前に** `last_updated_commit` 保存と `#ml-admin` 通知を行い、`UpdateResult.notified is True` を返すこと
   - ロールバック時に `boot_sha` へ戻し、`channel:admin` と `channel:alerts` に通知して `notified=True` を返すこと
4. **Discord Bot テスト (`tests/mlgate_adapters/discord/test_discord.py`)**
   - `MlgateDiscordBot.on_ready()` が初回のみ `#ml-admin` へ起動完了通知を送り、再接続時の 2 回目 `on_ready()` では重複送信しないこと

### リスクと対策

- **`mlgate_core` の境界違反**: `render_*`・`GitSyncState`・`UpdateResult`・`run_5m_tasks` には一切の外部 I/O（`subprocess` / `discord` / `httpx`）を持ち込まない。`tests/test_layers.py` で検証する。
- **`systemctl restart` 失敗時の状態不整合**: 再起動直前に `last_updated_commit` を書き込むが、`systemctl restart` が非ゼロ終了した場合は `except` 節で `restore_from(backup_path)` が走るため `bot_state` もロールバックされる。
- **既存テストへの影響**: `GitSyncState` / `UpdateResult` / `sync_machines_from_yaml` / `render_self_updated` の新引数はすべて後方互換デフォルト値を持つ。

---

## 段階 2〜3: テスト実装・機能実装

- テストを先に追加し、期待どおりの red（`ImportError` / `TypeError` / `AssertionError`）を確認してから実装へ進んだ。
- テスト修正の記録: `tests/mlgate_adapters/discord/test_discord.py` の `_FakeChannel` に `send` メソッドと `_ADMIN_CH_ID` が無かったためテストフィクスチャ側を補完した。`tests/mlgate_adapters/git/test_git_adapters.py` の `_OrderTrackingCmdRunner.run` に `@override` を付与した。
- `just run`（pre-commit / pytest 472 passed / pyright 0 errors）通過。

---

## 段階 4: 自己レビュー・リファクタリング

`git diff main -- src/` を通しで確認した。

- **指摘・対応**: `MlgateDiscordBot._notify_startup()` で `read_repo_head_info` が `subprocess.run` を同期実行していたため、`asyncio.to_thread` 経由に変更してイベントループをブロックしないようにした。
- **不変条件チェック**:
  - `mlgate_core` は外部 I/O 非依存（`tests/test_layers.py` 通過）。
  - 純粋 render 関数は `_apply_env_tag` 適用済み。
  - カプセル化（`_startup_notified`, `_boot_sha`, `_short_sha`, `_send_notification`, `_notify_startup`）遵守。
  - diff の全行が要求（`main` 追従通知・`GitSelfUpdater` 修正・起動完了通知）にトレース可能。

---

## 段階 5: ドキュメント

- `specs/05_discord_spec.md` の自動通知表に git `main` 追従・同期結果の内訳および `ml-gate` 起動完了通知を反映。
- `CHANGELOG.md` の `[Unreleased]`（`Added` / `Fixed`）に追記。
