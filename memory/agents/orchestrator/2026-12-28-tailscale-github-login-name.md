# 2026-12-28: Tailscale GitHub / Passkey ログイン名（`@github` / `@passkey`）対応

- ブランチ: `fix/2026-12-28/tailscale-github-login-name`
- 方針: ユーザー合意済みの **案 A**（Tailscale 公式の非ドメイン IdP サフィックス `@github` / `@passkey` をホワイトリストで許可し、招待処理・UI 文言・ドキュメントを同期する。DB カラム名 `ts_email` は変更しない）

## 段階 1: 計画

### 公開インターフェース・仕様

1. `src/mlgate_core/validation.py`
   - `TAILSCALE_IDP_LOGIN_DOMAINS: frozenset[str] = frozenset({"github", "passkey"})` を定義する。
   - `validate_ts_email(email: str) -> str`（シグネチャ不変）:
     - 前後空白除去後、空・空白含有・`@` 分割数 != 2・ローカル部空・ドメイン部空は `ValidationError`。
     - `domain.lower() in TAILSCALE_IDP_LOGIN_DOMAINS` なら有効として `cleaned` を返す。
     - それ以外は従来どおり `.` 必須、先頭/末尾 `.` 禁止、`..` 禁止。
2. `src/mlgate_adapters/tailscale/client.py`
   - `HttpxTailscaleClient.invite_user(email)`:
     - `GET /users` で既メンバー検索（`loginName` 大文字小文字無視、`active`/`idle`）を先に実行し、一致すれば `accepted=True, manual_invite_required=False`。
     - 未参加かつドメイン部に `.` を含まない（`@github` / `@passkey` 等の非メール形式）場合は、`POST /user-invites` を呼ばず即 `TailscaleInvite(id="", email=cleaned_email, invite_url=None, accepted=False, manual_invite_required=True)` を返す。
   - `is_member()` / `sync_acl()` は `@github` / `@passkey` でもそのまま一致・管理ルール判定が機能することを契約テストで担保する。
3. `src/mlgate_adapters/discord/modals.py`
   - `RegisterModal.ts_email` の `label` を `"Tailscale アカウント（メール / @github 等）"`、`placeholder` を `"alice@example.com / username@github"` に更新。
4. `src/mlgate_core/render.py` / `src/mlgate_core/usecases/_common.py`
   - `render_register_reply` / `render_admin_user_registered` / `render_tailscale_invite_pending_alert` / `_ensure_tailscale_member_confirmed` の文言を、通常メールアドレスと `@github` / `@passkey` の両方に自然な表現へ調整（非メール形式の手動招待通知には招待リンク発行の案内を添える）。
5. ドキュメント同期
   - `specs/02_user_management_spec.md`、`specs/12_user_guide.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md`

### テスト観点

- `tests/mlgate_core/test_validation.py`:
  - `@github` / `@passkey`（大文字混在・前後空白含む）が通ること
  - `a@localhost` / `alice@gmail` / `@github` / `a b@github` 等が引き続き弾かれること
- `tests/mlgate_adapters/tailscale/test_tailscale_client.py`:
  - `is_member` が `myxyy@github` を大文字小文字無視で判定できること
  - `invite_user` が既参加 `myxyy@github` なら `accepted=True`、未参加 `@github`/`@passkey` なら `POST /user-invites` を呼ばず `manual_invite_required=True` を返すこと
  - `sync_acl` が `@github` ユーザーの既存管理ルールを置換し新ルールを書き込めること
- `tests/mlgate_core/test_render.py`:
  - `render_admin_user_registered` が非メール形式（`myxyy@github`）の手動招待通知で招待リンク案内を含むこと、通常メールでは従来どおり案内すること

### リスクと設計境界

- `src/mlgate_core/` に外部依存を追加しない（標準ライブラリのみ）。
- 既存の `test_invalid_ts_email`（`a@localhost` 拒否等）の契約を壊さない。

## 段階 2〜5 実施記録

- **段階 2（テスト実装）**: `tests/mlgate_core/test_validation.py`・`tests/mlgate_adapters/tailscale/test_tailscale_client.py`・`tests/mlgate_core/test_render.py` に `@github` / `@passkey` の入力検証・メンバー確認・手動招待スキップ・ACL 同期・管理者通知のテストを追加し、8 件が期待どおり失敗（Red）することを確認。
- **段階 3（機能実装）**: `TAILSCALE_IDP_LOGIN_DOMAINS` / `is_tailscale_idp_login` / `validate_ts_email`、`HttpxTailscaleClient.invite_user`、`RegisterModal`、`/register` コマンド説明、`render_register_reply` / `render_admin_user_registered` / `render_tailscale_invite_pending_alert` / `_ensure_tailscale_member_confirmed` を更新し、`just run` が全通過。
- **段階 4（自己レビュー・リファクタリング）**: `git diff` 通読で設計境界・エッジケースを確認。`is_tailscale_idp_login` に空ローカル部ガード (`bool(local)`) を追加して未検証入力への安全性を補強。
- **段階 5（ドキュメント同期）**: `specs/02_user_management_spec.md`、`specs/12_user_guide.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md` を現状コードに同期。
