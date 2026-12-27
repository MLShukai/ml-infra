# Tailscale 招待完了前のコマンド実行ガードと `#ml-alerts` 通知

ブランチ: `feature/2026-12-27/tailscale-invite-guard`
Worktree: `.agents/worktrees/tailscale-invite-guard`

## 段階 1: 計画

### 要件

1. ユーザーが `/register` を実行した後、Tailscale（ML 専用 Tailnet）への参加（招待の承諾）が完了する前に `/register` 以外のコマンド・UI 操作を実行した場合：
   - 実行を拒否し、先に Tailscale 招待を完了するよう案内メッセージを表示する（登録済みメールアドレスおよび `/register` でのメール修正案内を含む）。
   - 同時に `#ml-alerts`（論理宛先 `channel:alerts`）へ専用アラート（コマンド名・ユーザー名・Discord ID・Tailscale メールアドレス・対応案内）を 1 通送信する（`user_command_error` との二重送信を防止する）。
2. `/register` は招待未完了の状態でも引き続き実行可能とする（メールアドレスの修正・招待再送のため）。
3. ユーザーが Tailnet に参加完了（`status` が `active` または `idle`）した後は、次のコマンド実行時に自動で参加完了を確認・記録し、そのままコマンドを通す。

### 設計判断（推奨案）

1. **メンバー参加判定（`TailscaleClient.is_member`）**:
   - `HttpxTailscaleClient.is_member(email)` で実機検証済みの `GET /api/v2/tailnet/{tailnet}/users` を参照し、`loginName` 一致（大文字小文字無視）かつ `status in {"active", "idle"}` を満たすときのみ `True` を返す（`needs-approval`・`suspended`・`over-billing-limit`・`deleted` は未完了扱い）。
   - Tailscale API が非 2xx・ネットワークエラー・不正 JSON を返した場合は `False` と誤認せず `ExternalServiceError` を送出する（fail-closed）。
   - 既存の `invite_user` 内の既メンバー判定も同じ `status in {"active", "idle"}` 条件に揃える。
2. **確認済み状態の永続化（`bot_state`）**:
   - 既存パターンに倣い SQLite スキーマ変更を避け、`bot_state` に `ts_member_confirmed:<user_id> = <ts_email>` を保存する。
   - `/register`（初回・メール更新）時に `invite.accepted == True` なら保存、`False` ならクリア。本削除（`process_due_deletions`）時にもクリアする。
   - 未確認時のみ `tailscale.is_member(user.ts_email)` を呼び、`True` なら保存して通過する。これにより既メンバーの通常コマンドは追加 API コール 0 回・API 瞬断耐性を維持し、未参加ユーザーは参加完了直後に管理操作不要で自動解除される。
3. **共通ガードの一元化（`require_actor_user`）**:
   - `/register` 以外のすべての一般ユーザーコマンド・UI 操作は `require_actor_user` を通る（全呼び出し元が `async def`）。
   - `require_actor_user` を `async def` 化し、ロール・登録・削除予定のチェック後に Tailscale 参加確認と `#ml-alerts` 通知を一元的に行う。
   - 管理者専用操作（`require_admin_actor` 経路）は運用停止を防ぐためブロックしない。
4. **専用例外と二重アラート防止**:
   - `TailscaleInvitePendingError(PermissionDeniedError)` を追加し、`username` / `discord_id` / `ts_email` / `alert_notified` を保持する。
   - コア側で `notifier` 経由の `#ml-alerts` 送信（`kind="tailscale_invite_pending"`）に成功した場合は `alert_notified=True` とし、Discord アダプタ側の `notify_user_command_error` では二重送信をスキップする。
   - コア側で `notifier.send` が失敗した場合は警告ログを出して `alert_notified=False` のまま例外を送出し、ユーザーへの案内返信を妨げない。

### 公開インターフェース

1. `src/mlgate_core/errors.py`:
   ```python
   class TailscaleInvitePendingError(PermissionDeniedError):
       def __init__(
           self,
           message: str,
           *,
           username: str,
           discord_id: str,
           ts_email: str,
           alert_notified: bool = False,
       ) -> None: ...
   ```
2. `src/mlgate_core/ports.py`:
   - `TailscaleClient.is_member(self, email: str) -> bool`
3. `src/mlgate_adapters/tailscale/client.py`:
   - `HttpxTailscaleClient.is_member(self, email: str) -> bool`
4. `src/mlgate_core/render.py`:
   ```python
   def render_tailscale_invite_pending_alert(
       *,
       command: str,
       username: str,
       discord_id: str,
       ts_email: str,
       env_tag: str = "",
   ) -> DiscordMessage: ...
   ```
5. `src/mlgate_core/usecases/_common.py`:
   - `async def require_actor_user(actor, registry, *, tailscale=None, notifier=None, command=None, config=None) -> User`
   - `ts_member_confirmed_state_key`, `record_ts_member_confirmed`, `clear_ts_member_confirmed`
6. `src/mlgate_core/usecases/{keys,status,vms}.py`:
   - `tailscale` / `notifier` / `config` 未所持のユーザー向けユースケースへ任意キーワード引数を追加し、`await require_actor_user(...)` へ渡す。
7. `src/mlgate_adapters/{discord/commands.py,discord/views.py,discord/error_alert.py,cli/app.py}`:
   - `/register` 以外の全ユーザーコマンド・UI 操作から `tailscale`・`notifier`・`config` を注入する。
   - `notify_user_command_error` で `alert_notified=True` の `TailscaleInvitePendingError` はスキップする。

### テスト観点

1. `tests/mlgate_adapters/tailscale/test_tailscale_client.py`:
   - `is_member`: `active` / `idle`（大文字小文字無視）で `True`、未登録 / `needs-approval` / `suspended` / `over-billing-limit` / `deleted` で `False`、HTTP 500 / 不正 JSON / 通信エラーで `ExternalServiceError`。
   - `invite_user`: `needs-approval` を既メンバー扱いしないこと。
2. `tests/mlgate_core/test_render.py`:
   - `render_tailscale_invite_pending_alert` の出力内容、`suppress_mentions=True`、`env_tag`、サニタイズ、2000 文字上限保護。
3. `tests/mlgate_core/test_users.py`:
   - invite 未完了ユーザーが `/register` 以外の全一般ユーザーユースケースを実行すると `TailscaleInvitePendingError` で拒否され、`channel:alerts` に `kind="tailscale_invite_pending"` が送信されること。
   - `/register`（メール更新含む）は未完了でも実行でき、メール変更時は確認状態がクリアされること。
   - Tailnet 参加完了後にコマンドを実行すると自動通過＆`bot_state` 記録され、以後は `is_member` を再呼び出ししないこと。
   - 登録時に既メンバー（`accepted=True`）なら初回から `is_member` 不要で通過すること。
   - 管理者の管理コマンドはブロックされないこと。
   - `notifier.send` 失敗時でも `TailscaleInvitePendingError` が送出されること。
4. `tests/mlgate_adapters/discord/test_discord.py`:
   - invite 未完了一般ユーザーの Discord コマンド（`/request`, `/key list`, `/status`, `/destroy`）および `#ml-status` ボタン操作で ephemeral 案内返信＋`#ml-alerts` への 1 通のみ通知（二重通知なし）。
   - `/register` は未完了でも動作すること。
   - `is_member` の `ExternalServiceError` 時は `🚨` のシステムエラーアラートが出ること。
5. `tests/mlgate_adapters/cli/test_cli.py`:
   - invite 未完了ユーザーの CLI コマンド（`status`, `request`, `key list` 等）が終了コード 1 で拒否され、`channel:alerts` に通知されること、`register` は通ること。

## 段階 2〜3: 実装・テスト調整記録

- 先行テスト `test_membership_confirmation_unlocks_caches_and_resets_on_email_change` 内で `ConfigListResult` のフィールド名を誤って `entries` としていたため、実定義の `items` に修正した。

## 段階 4: 自己レビュー結果と対応

- **指摘 1（大文字混在メールアドレスの照合バグ）**: `validate_ts_email` は大文字を保持するため、`HttpxTailscaleClient._find_existing_member_id` で `login_name.strip().lower() == cleaned_email` としていた箇所が大文字混じり入力（例: `Alice@Example.COM`）で常に不一致になる欠陥を発見。`target_email = cleaned_email.lower()` との比較に修正し、回帰テストを追加した。
- **指摘 2（ネスト平坦化）**: `src/mlgate_core/usecases/_common.py` の `require_actor_user` 内でネストが深くなっていたため、`_ensure_tailscale_member_confirmed` に切り出して early return で平坦化した。
- **境界・セキュリティ・テスト品質確認**:
  - `tests/test_layers.py` 通過（`mlgate_core` の外部 I/O 非依存とトップレベル import 維持）。
  - `TailscaleInvitePendingError.alert_notified` により Discord の `notify_user_command_error` との二重送信を防止済み。
  - `suppress_mentions=True`・`_sanitize_guest_text`・`_truncate_alert`・`env_tag` 適用済み。

## 段階 5: ドキュメント同期

- `specs/02_user_management_spec.md`（§6 コマンド仕様・§8 Tailscale ACL 連携）、`specs/05_discord_spec.md`（`#ml-alerts` チャンネル構成と通知一覧）、`CHANGELOG.md`（`Unreleased`）を更新した。
