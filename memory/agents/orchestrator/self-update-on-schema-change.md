# self-update-on-schema-change 開発記録

## 段階 1: 計画

### 背景と問題

`machines.yaml` のスキーマ拡張と `machines.yaml` の更新が同一コミットで `main` にマージされると、稼働中の旧 `ml-gate` プロセスが以下の鶏と卵状態に陥る。

1. `run_5m_tasks()` が `git_source.fetch_and_check()` で最新コミットを `git pull` し、旧プロセスの `parse_machines_data()` で新しい `machines.yaml` を検証して `ValidationError` になる。
2. `run_5m_tasks()` が `if git_state.error:` で早期リターンするため、後段の `self_updater.check_and_update()` に到達できず自動更新が止まる。
3. さらに `run_5m_tasks()` の git 同期失敗通知抑止キーと `GitSelfUpdater` の自己更新ロールバック記憶キーがどちらも `last_failed_commit` を共有しているため、CI 待機中などに `git_sync_failed` が記録されると `GitSelfUpdater` が同一コミットの自己更新までスキップしてしまう。

### 公開インターフェース

公開シグネチャ・戻り値型（`run_5m_tasks` / `Periodic5mResult` / `GitSyncState` / `LocalGitSource` / `GitSelfUpdater`）の変更はなし。

### 実装ステップ

1. `src/mlgate_adapters/git/source.py`:
   - `LocalGitSource.fetch_and_check()` の `(ValidationError, yaml.YAMLError, OSError)` 捕捉パスでも `branch`・`commit_subject`・`ci_passed = self._check_github_ci(commit_sha)` を設定して返す。
2. `src/mlgate_core/usecases/_common.py`:
   - `LAST_FAILED_COMMIT_KEY = "last_failed_commit"` を `LAST_GIT_SYNC_FAILED_COMMIT_KEY = "last_git_sync_failed_commit"` へ分離し、`GitSelfUpdater` の `_LAST_FAILED_COMMIT_KEY = "last_failed_commit"` と衝突しないようにする。
3. `src/mlgate_core/usecases/periodic.py`:
   - 自己更新呼び出しと通知処理を内部ヘルパー `_maybe_run_self_update(...)` に集約する。
   - `git_state.error` 発生時でも、`bool(git_state.commit_sha)` かつ `git_state.ci_passed is True` であれば `_maybe_run_self_update(...)` を試みる。
   - 自己更新が成功（`update_res.updated is True`）した場合は `git_sync_failed` 通知と `LAST_GIT_SYNC_FAILED_COMMIT_KEY` 記録をスキップし、`Periodic5mResult(git_synced=False, error=None, self_update=update_res)` を返す。
   - 自己更新が行われなかった（CI 未通過/不明・未設定・スキップ・ロールバック等）場合は従来どおり `LAST_GIT_SYNC_FAILED_COMMIT_KEY` で重複抑止しつつ `git_sync_failed` を通知し、`Periodic5mResult(git_synced=False, error=git_state.error, self_update=update_res)` を返す。

### テスト観点

- `tests/mlgate_core/test_periodic.py`:
  - `machines.yaml` パース失敗時、`ci_passed=False` では自己更新せず `git_sync_failed` を通知し、`last_failed_commit` を汚さないこと。同一コミットで `ci_passed=True` に変わったら自己更新が走り `error=None`・`git_sync_failed` なしになること。
  - `ci_passed=True` でも `self_updater` が `skipped=True` または `rolled_back=True` を返した場合は `git_sync_failed` を通知し `error` と `self_update` を返すこと。
  - `commit_sha=""`（`git fetch`/`git pull` 失敗）では `ci_passed=True` でも `self_updater` を呼ばないこと。
- `tests/mlgate_adapters/git/test_git_adapters.py`:
  - `LocalGitSource.fetch_and_check()` が `machines.yaml` 検証エラー時にも `commit_sha`・`branch`・`commit_subject`・`ci_passed` を返すこと。
  - 実 `SqliteRegistry` + `GitSelfUpdater` + `run_5m_tasks` の組み合わせで、CI 未完了の 1 回目の `git_sync_failed` が 2 回目（CI 通過後）の `GitSelfUpdater` 実行を妨げないこと。

### リスクと境界確認

- `mlgate_core` の外部 I/O 非依存: 追加 import なし（境界維持）。
- 破壊的 `machines.yaml` が `main` に紛れ込んだ場合: CI が落ちるため `ci_passed=False` となり自己更新されず、確実に `git_sync_failed` で通知される。仮に CI が通った後にローカル破損等で失敗しても、再起動後は `last_updated_commit == commit_sha` のため再更新せず `git_sync_failed` を通知する。

## 段階 2: テスト実装

- `tests/mlgate_core/test_periodic.py` に以下を追加し、実装前に red を確認した:
  - `test_5m_self_updates_on_schema_parse_error_when_ci_passed`
  - `test_5m_notifies_git_sync_failed_when_error_self_update_skipped_rolled_back_or_no_sha`
- `tests/mlgate_adapters/git/test_git_adapters.py` に以下を追加し、実装前に red を確認した:
  - `TestLocalGitSource.test_populates_ci_status_and_commit_metadata_on_machines_yaml_validation_error`
  - `TestGitSelfUpdater.test_5m_git_sync_error_while_ci_pending_does_not_block_git_self_updater_after_ci_passes`

## 段階 3: 機能実装

- `src/mlgate_adapters/git/source.py`: `ValidationError`/`YAMLError`/`OSError` パスで `branch`・`commit_subject`・`ci_passed` を補完。
- `src/mlgate_core/usecases/_common.py`: `LAST_FAILED_COMMIT_KEY` を `LAST_GIT_SYNC_FAILED_COMMIT_KEY = "last_git_sync_failed_commit"` に分離。
- `src/mlgate_core/usecases/periodic.py`: `_maybe_run_self_update` へ集約し、`git_state.error` 経路でも `commit_sha` 非空かつ `ci_passed is True` なら自己更新を先行試行するよう実装。
- `just run` 通過（pre-commit 全項目 Passed、pytest 709 passed / 10 skipped、pyright 0 errors）。

## 段階 4: 自己レビュー・リファクタリング

- `git diff` を全行確認。要求範囲外の差分なし、`mlgate_core` の外部 I/O 境界維持、`_maybe_run_self_update` による重複排除済みで追加整理点なし。

## 段階 5: ドキュメント

- `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。仕様書（`specs/`）の変更は不要。
