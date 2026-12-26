# 一般ユーザーコマンド失敗時の `#ml-alerts` 通知

ブランチ: `feature/2026-12-27/user-command-error-alert`
Worktree: `.agents/worktrees/user-command-error-alert`

## 段階 1: 計画

### 要件

一般ユーザー（`ml-admin` ロールを持たない利用者）が Discord 上で実行したコマンド・UI 操作がエラーにより失敗したとき、返信が ephemeral のため管理者が気付けない問題を解消する。失敗時にエラー内容・実行者・コマンド名・安全な引数を `#ml-alerts`（論理宛先 `channel:alerts`）へ通知する。

### 設計判断（推奨案）

1. **通知対象ユーザー**: `not actor.has_admin_role`
   - 管理者（`ml-admin`）自身の操作エラーは本人が ephemeral 返信で確認できるため通知しない。
   - 一般ユーザー（`ml-user` のみ、およびロール未付与の一般メンバー）は通知対象とする（ロール付与漏れによる `PermissionDeniedError` も捕捉可能）。
2. **通知対象エラー**: 全失敗（`MlgateError` 全サブクラス＋未捕捉 `Exception` / `AppCommandError`）を通知し、重大度アイコンで区別する。
   - `ExternalServiceError` および `MlgateError` 以外の例外 → `🚨`（外部障害・システム異常）
   - その他の `MlgateError`（`ValidationError` / `PermissionDeniedError` / `NotFoundError` / `ConflictError` / `StateError`）→ `⚠️`（操作・状態エラー）
   - `suppress_mentions=True` とし、通知音によるアラート疲れを避けつつ取りこぼしを防ぐ。
   - 最後の報告で「入力ミス等のドメインエラーを除外してシステム/外部障害のみに絞るか」をユーザーに確認事項として提示する。
3. **秘密情報・長大値の保護**:
   - 引数キーのうち機密・長大になり得るもの（`key`, `ssh_keys`, `password`, `secret`, `token`）は `<redacted>` に置換する。
   - すべてのユーザー由来テキストは改行・バッククォートを無害化し文字数を制限、全体も Discord の 2000 文字上限未満（1800 文字 + `env_tag`）に切り詰める。
4. **設計境界**:
   - 純粋レンダリング関数 `render_user_command_error_alert` を `src/mlgate_core/render.py` に追加（外部 I/O 非依存）。
   - Discord アダプタ側の共通通知ヘルパー `notify_user_command_error` を `src/mlgate_adapters/discord/error_alert.py` に新設し、`commands.py` / `modals.py` / `views.py` / `bot.py` の全失敗経路から呼び出す。
   - 通知送信自体が失敗してもユーザーへの ephemeral 返信を壊さない（ログ警告のみで握りつぶす）。

### 公開インターフェース

1. `src/mlgate_core/render.py`:
   ```python
   def render_user_command_error_alert(
       *,
       command: str,
       actor_name: str,
       actor_discord_id: str,
       error_type: str,
       error_message: str,
       is_system_error: bool = False,
       arguments: Mapping[str, str] | None = None,
       env_tag: str = "",
   ) -> DiscordMessage: ...
   ```
2. `src/mlgate_adapters/discord/error_alert.py`:
   ```python
   async def notify_user_command_error(
       runtime: RuntimeContainer,
       interaction: discord.Interaction,
       error: BaseException,
       *,
       command: str | None = None,
       arguments: Mapping[str, object] | None = None,
   ) -> None: ...
   ```
3. `ConfirmView.__init__`（`src/mlgate_adapters/discord/views.py`）:
   - 既存のシグネチャと後方互換な任意キーワード引数 `runtime: RuntimeContainer | None = None`, `command: str | None = None`, `arguments: Mapping[str, object] | None = None` を追加。

### 変更対象ファイル

- `src/mlgate_core/render.py`
- `src/mlgate_adapters/discord/error_alert.py`（新規）
- `src/mlgate_adapters/discord/commands.py`
- `src/mlgate_adapters/discord/modals.py`
- `src/mlgate_adapters/discord/views.py`
- `src/mlgate_adapters/discord/bot.py`
- `tests/mlgate_core/test_render.py`
- `tests/mlgate_adapters/discord/test_discord.py`
- `specs/05_discord_spec.md`
- `CHANGELOG.md`

### テスト観点

1. **純粋レンダリング (`tests/mlgate_core/test_render.py`)**:
   - `is_system_error=True` で `🚨`、`False` で `⚠️` を出力する。
   - コマンド名・実行者名・Discord ID・エラー種別・エラー内容・引数を含む。
   - `ephemeral=False`, `suppress_mentions=True`, `env_tag` 付与。
   - 長大なエラー文・改行・バッククォート・`@everyone` を含む入力が安全に整形され 2000 文字未満に収まる。
   - 引数が空/None のときは引数行を省略する。
2. **Discord アダプタ契約 (`tests/mlgate_adapters/discord/test_discord.py`)**:
   - 一般ユーザー（`ml-user` のみ）がスラッシュコマンドで `MlgateError`（ドメインエラー / `ExternalServiceError`）または予期しない `Exception` に失敗したとき、`channel:alerts` に `kind="user_command_error"` で通知される。
   - 管理者（`ml-admin`）が同じエラーを起こしたときは `channel:alerts` へ通知されない。
   - ロールなしユーザーが `/register` 等で権限エラーになったとき、`channel:alerts` へ通知される。
   - `RegisterModal.on_submit` 失敗時に `ssh_keys` が `<redacted>` となり公開鍵本体が漏洩しないこと。
   - `/key add` 失敗時に `namespace.key` が `<redacted>` となり、他コマンド（例: `/request`）の通常引数（`flavor` 等）は含まれること。
   - `/destroy` の確認前エラー・確認ボタン押下後（`ConfirmView`）エラーの双方で一般ユーザー時のみ通知されること。
   - `#ml-status` ボードボタン（`board:mine`）および `StatusRefreshButton` エラーで一般ユーザー時のみ通知されること。
   - `bot.tree.on_error` で `CommandInvokeError` がアンラップされて元の例外型・メッセージが通知されること（一般ユーザーのみ）。
   - `notifier.send` が例外を投げても、ユーザーへの ephemeral エラー返信は正常に完了すること。

## 段階 2〜3: 実装・テスト調整記録

- 先行テスト実行時、`add_keys` が不正な SSH 鍵行に対して例外を投げず `AddKeysResult(added_count=0, ...)` を正常返却する仕様であることを確認したため、`/key add` の機密引数マスク検証テストを未登録ユーザー（`PermissionDeniedError` 経路）に調整した。

## 段階 4: 自己レビュー結果と対応

- **指摘 1（エラー通知の抜け防止）**: `send_interaction_message` / `edit_interaction_message` が `discord.NotFound` 等で失敗した場合、その直後に置いていた `notify_user_command_error` がスキップされるリスクがあった。→ `_run_ephemeral`・`RegisterModal.on_submit`・`ConfirmView._handle_confirm`・`views.py` の各ステータスハンドラで `try ... finally` 構造にし、応答送信の成否にかかわらず確実に `#ml-alerts` 通知されるよう修正した。
- **指摘 2（ログ記録と重複整理）**: `_run_ephemeral` で `ExternalServiceError` 発生時に `_LOGGER.warning` を出力するよう追加し、`RegisterModal.on_submit` の重複通知呼び出しを `caught` 変数 1 箇所へ集約した。
- **境界・セキュリティ確認**: `tests/test_layers.py` 通過（`mlgate_core` の外部 I/O 非依存とトップレベル import 維持）、`pyright` strict 0 errors、機密引数マスクおよび `suppress_mentions=True`・`env_tag` 適用・2000 文字上限保護を確認済み。

## 段階 5: ドキュメント同期

- `specs/05_discord_spec.md`（チャンネル構成と通知一覧）および `CHANGELOG.md`（`Unreleased`）を更新した。
