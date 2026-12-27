# `#ml-readme` の起動時即時同期と送信エラーログ出力

ブランチ: `fix/2026-12-27/readme-startup-sync`
Worktree: `.agents/worktrees/readme-startup-sync`

## 段階 1: 計画

### 原因分析

`#ml-readme` になかなか投稿されない原因は次の 3 点。

1. **初回投稿まで 5 分待たされる**: `sync_readme_channel` は 5 分周期ループ（`run_5m_tasks`）内でのみ呼ばれており、`SchedulerLoop._run_ticker` が先頭で `await self._wait_interval(300.0)` を行うため、Bot 起動・再起動（`just gate-discord prod` 含む）のたびに最低 5 分間 `#ml-readme` が空のままになる。5 分以内に再起動するとタイマーがリセットされる。
2. **git 同期失敗時にローカル README すら投稿されない**: `prod` 環境では `LocalGitSource.fetch_and_check()` が `git fetch` / `git pull --ff-only` 失敗時に早期 return するため、起動時にローカルの `docs/discord-readme.md` を同期する経路がないと投稿されない。
3. **Discord API エラーが無言で握りつぶされる**: `DiscordNotifier` が `discord.Forbidden` / `discord.NotFound` / `discord.HTTPException` を捕捉した際にログを出力せず `None` / `False` を返すため、権限不足やチャンネル ID 誤りでも `journalctl` から原因を追えない。

### 設計判断

1. **起動時即時同期（`MlgateDiscordBot.on_ready`）**:
   - 初回 `on_ready()` 時にローカルの `docs/discord-readme.md`（`settings.paths.user_guide_path`）を読み込み、`settings.discord.channel_readme` が設定されている場合のみ `runtime.mutation_lock` 配下で `sync_readme_channel(...)` を実行する。
   - `sync_readme_channel` はコンテンツハッシュで冪等なため、すでに最新が投稿済みの再起動では Discord API 呼び出しを行わない。未投稿・`just gate-discord prod` による `status_messages` クリア直後は即座に投稿される。
   - 再接続による 2 回目以降の `on_ready()` では重複実行しない（起動時 1 回のみ）。失敗してもログ警告のみで Bot 起動自体は継続し、以後の 5 分周期で再試行される。
2. **ローカル README 読み込みの共通化（`mlgate_adapters.git.source`）**:
   - `read_local_readme(repo_dir: Path, user_guide_path: Path | None) -> str | None` を `src/mlgate_adapters/git/source.py` に追加し、`LocalGitSource` とパス解決ロジック（`_resolve_guide_path`）を共有する。
3. **Discord 送信エラーの可視化（`DiscordNotifier`）**:
   - `_resolve_channel` / `send` / `edit` / `delete_message` で Discord API 例外（`NotFound` / `Forbidden` / `HTTPException`）を捕捉した際に `_LOGGER.warning` で宛先・チャンネル ID・例外を出力する（`dm:` の `Forbidden` でフォールバックが有効な通常動作は除く、または debug/warning を適切に扱う）。
4. **設計境界の維持**:
   - `src/mlgate_core/` への変更なし（既存の純粋ユースケース `sync_readme_channel` をそのまま利用）。

### 公開インターフェース

1. `src/mlgate_adapters/git/source.py`:
   ```python
   def read_local_readme(
       repo_dir: Path,
       user_guide_path: Path | None,
   ) -> str | None: ...
   ```
2. `MlgateDiscordBot.on_ready()`（`src/mlgate_adapters/discord/bot.py`）:
   - シグネチャ変更なし。初回起動時に `channel_readme` 設定済みかつローカル README が存在する場合に `#ml-readme` を即時同期する。
3. `DiscordNotifier`（`src/mlgate_adapters/notify/discord_notifier.py`）:
   - シグネチャ・戻り値変更なし。チャンネル解決・送信・編集・削除の Discord API エラー時に警告ログを出力する。

### 変更対象ファイル

- `src/mlgate_adapters/git/source.py`
- `src/mlgate_adapters/discord/bot.py`
- `src/mlgate_adapters/notify/discord_notifier.py`
- `tests/mlgate_adapters/git/test_git_adapters.py`
- `tests/mlgate_adapters/discord/test_discord.py`
- `tests/mlgate_adapters/notify/test_notifiers.py`
- `docs/operator-setup.md`
- `specs/05_discord_spec.md`
- `CHANGELOG.md`

### テスト観点

1. `tests/mlgate_adapters/git/test_git_adapters.py`:
   - `read_local_readme` が相対パス（`repo_dir` 基準）・絶対パスを読み込めること。
   - `user_guide_path=None` やファイル不在時に `None` を返すこと（CWD の実ファイルへフォールバックしないこと）。
2. `tests/mlgate_adapters/discord/test_discord.py`:
   - `channel_readme` が設定されておりローカル `docs/discord-readme.md` が存在するとき、`bot.on_ready()` で即座に `#ml-readme` へ投稿され、`status_messages` に記録されること。
   - 2 回目の `bot.on_ready()`（再接続）で重複投稿されないこと。
   - すでに同じ内容が `status_messages` に記録されている状態での新規 Bot 起動時は、再投稿・編集が起きないこと（冪等性）。
   - `channel_readme` 未設定時・ファイル不在時は投稿を試みず正常完了すること。
   - 同期中に例外が発生しても警告ログを出して `on_ready()` 自体は失敗しないこと。
3. `tests/mlgate_adapters/notify/test_notifiers.py`:
   - チャンネル送信・解決が `discord.Forbidden` / `discord.NotFound` / `discord.HTTPException` で失敗したとき、戻り値は `None` のまま警告ログが出力されること。

## 段階 2〜3: 実装・テスト調整記録

- 先行テストがすべて期待どおり red になることを確認したうえで、`read_local_readme`、`MlgateDiscordBot._sync_readme_on_startup`、`DiscordNotifier` の警告ログを実装し、`just run`（530 passed / pyright strict 0 errors）を通過させた。

## 段階 4: 自己レビュー結果と対応

- **指摘 1（ファイル読み込み例外保護と不在時の可視化）**: `_sync_readme_on_startup` で `read_local_readme` 呼び出しが `try:` ブロック外にあったため、文字コード異常等で予期せぬ例外が出た場合に `on_ready()` 全体が中断する可能性があった。→ `read_local_readme` も `try:` ブロック内に移し、ファイル不在時は `_LOGGER.warning` を出力するよう改善した。
- **境界・セキュリティ確認**: `src/mlgate_core/` の変更なし、`tests/test_layers.py` 通過、カプセル化（`_` prefix）準拠、秘密情報・本番隔離の違反なしを確認済み。

## 段階 5: ドキュメント同期

- `docs/operator-setup.md`（起動時即時同期の反映および誤っていた `just ctl tick --kind 5m` 記述の解消）、`specs/05_discord_spec.md`、`CHANGELOG.md`（`Unreleased` → `Fixed`）を更新した。
