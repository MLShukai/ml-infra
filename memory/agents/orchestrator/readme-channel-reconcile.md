# `#ml-readme` の実チャンネル照合ベース同期への刷新

ブランチ: `fix/2026-12-27/readme-channel-reconcile`
Worktree: `.agents/worktrees/readme-channel-reconcile`

## 段階 1: 計画

### 問題と原因

従来の `sync_readme_channel` は SQLite の `status_messages` テーブルに保存した `content_hash` だけを見て更新有無を判断していた。そのため、以下の状況で `#ml-readme` に一切投稿されなくなる不具合があった。

1. `mlgatectl`（`ConsoleNotifier`）経由で `tick 5m` 等が実行されると、擬似 ID `console-1` と現在の `content_hash` が `status_messages` に記録され、以後 `ml-gate.service` が「投稿済み（`unchanged`）」と誤認して永続スキップする。
2. Discord チャンネル上で `#ml-readme` のメッセージが手動削除・手動編集されても、Markdown ファイル側が変わらない限り検知できず復旧しない。

### 設計判断

1. **真実のソースを実際の Discord チャンネルにする**:
   - `src/mlgate_core/types.py` に純粋な `ChannelMessage(message_id: str, content: str)` を追加。
   - `src/mlgate_core/ports.py` の `Notifier` Protocol に `async def list_channel_messages(self, channel: str, *, limit: int = 50) -> tuple[ChannelMessage, ...] | None` を追加。
     - `tuple[ChannelMessage, ...]`: チャンネルに現在存在する自 Bot 投稿一覧（古い順）。空チャンネルは `()`。
     - `None`: チャンネル未設定・参照不可・非 Discord 環境（`ConsoleNotifier` 等）。この場合は投稿も削除も行わず安全にスキップする。
2. **`sync_readme_channel` の単純化**:
   - DB の `status_messages` に依存せず、`actual = await notifier.list_channel_messages(channel_id)` の結果と `render_readme_pages(...)` を直接比較する。
   - 既存メッセージが無ければ `send` で投稿、あれば `content.strip()` を比較して一致なら `unchanged`、変化があれば `edit`（失敗時は `send` で再投稿）で更新する（`edit` により先頭メッセージリンク `MLGATE_DOCS__USER_GUIDE_URL` を維持）。
   - `actual[len(pages):]` の余剰 Bot メッセージは `delete_message` で削除する。
   - 0.x 規約に従い、不要になった `registry`・`clock` 引数は `sync_readme_channel` から削除する。
3. **`DiscordNotifier` の履歴取得**:
   - `channel.history(limit=limit, oldest_first=True)` を読み、自 Bot の投稿（`client.user.id` 一致、未ログインテスト時は `author.bot`）のみを返す。
   - `NotFound` / `Forbidden` / `HTTPException` 時は警告ログを出力して `None` を返す。
4. **`ConsoleNotifier` の安全性**:
   - `list_channel_messages` は常に `None` を返し、CLI 実行が実チャンネル照合や本番 DB を汚さないようにする。

### 公開インターフェース

1. `src/mlgate_core/types.py`:
   ```python
   @dataclass(frozen=True, slots=True)
   class ChannelMessage:
       message_id: str
       content: str
   ```
2. `src/mlgate_core/ports.py` (`Notifier`):
   ```python
   async def list_channel_messages(
       self, channel: str, *, limit: int = 50
   ) -> tuple[ChannelMessage, ...] | None: ...
   ```
3. `src/mlgate_core/usecases/status.py`:
   ```python
   async def sync_readme_channel(
       markdown_text: str,
       *,
       notifier: Notifier,
       channel_id: str = "channel:readme",
       config: CoreConfig | None = None,
   ) -> ReadmeSyncResult: ...
   ```

### 変更対象ファイル

- `src/mlgate_core/types.py`
- `src/mlgate_core/ports.py`
- `src/mlgate_core/usecases/status.py`
- `src/mlgate_core/usecases/periodic.py`
- `src/mlgate_adapters/notify/discord_notifier.py`
- `src/mlgate_adapters/notify/console.py`
- `src/mlgate_adapters/notify/memory.py`
- `src/mlgate_adapters/discord/bot.py`
- `src/mlgate_adapters/daemon.py`
- `src/mlgate_adapters/runtime.py`
- `tests/mlgate_core/conftest.py`
- `tests/mlgate_core/test_periodic.py`
- `tests/mlgate_adapters/notify/test_notifiers.py`
- `tests/mlgate_adapters/discord/test_discord.py`
- `tests/mlgate_adapters/http_install/test_http_install_server.py`
- `specs/05_discord_spec.md`
- `CHANGELOG.md`

## 段階 2〜3: 実装・テスト記録

- 先行テストが red であることを確認後、`ChannelMessage`、`Notifier.list_channel_messages`、実チャンネル照合ベースの `sync_readme_channel`、および各 Notifier 実装（Discord / Console / Memory / Daemon / Runtime）を実装。
- `test_5m_readme_sync_is_noop_when_channel_unconfigured` のアサーションを `channel:admin` 通知と区別して `channel:readme` 宛に絞り込み、`just run`（531 passed / pyright strict 0 errors）を通過させた。

## 段階 4: 自己レビュー結果

- `src/` の全 diff を確認し、整理点なし。
- 設計境界（`mlgate_core` の stdlib-only 維持、`tests/test_layers.py` 通過）、カプセル化（`_` prefix）、エッジケース（`actual is None` 時の安全スキップ、`strip()` による前後空白正規化、自 Bot 投稿のみのフィルタリング）を確認済み。

## 段階 5: ドキュメント同期

- `specs/05_discord_spec.md` と `CHANGELOG.md` を更新した。
