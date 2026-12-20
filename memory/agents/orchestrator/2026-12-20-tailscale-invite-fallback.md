# 2026-12-20: Tailscale `invite_user` の既メンバー判定と OAuth 404 手動招待フォールバック

## 原因（実機確認済み）

- `ml-gate` の OAuth クライアント（`granted_scopes = ["devices:core:read", "devices:posture_attributes", "policy_file", "users"]`）で以下を実機確認：
  - `GET` / `POST /api/v2/tailnet/tail070ef0.ts.net/acl` → `200 OK`
  - `GET /api/v2/tailnet/tail070ef0.ts.net/users` → `200 OK`（`users[].loginName` が取得可能）
  - `GET` / `POST /api/v2/tailnet/{tail070ef0.ts.net|Tyv9g68PgL11CNTRL|-}/user-invites` → すべて `404 {"message":"not found"}`
- Tailscale API v2 の仕様上、OAuth クライアントの `users` スコープは `user-invites` を含まず、`user-invites` エンドポイント自体が 404 となる。さらに既存実装は既メンバー（管理者本人含む）に対しても無条件で `POST /user-invites` を呼んで `/register` 全体を失敗させていた。

## 段階 1: 計画

### 公開インターフェース変更

1. `src/mlgate_core/types.py`:
   - `TailscaleInvite`: `manual_invite_required: bool = False` を追加
   - `RegisterResult`: `ts_already_member: bool = False`, `ts_manual_invite_required: bool = False` を追加
2. `src/mlgate_adapters/tailscale/client.py`:
   - `HttpxTailscaleClient.invite_user(email)`:
     1. まず `GET /api/v2/tailnet/{tailnet}/users` で `loginName` 一致（大文字小文字無視、`status != "deleted"`）の既存メンバーを検索し、見つかれば `POST /user-invites` を呼ばず `TailscaleInvite(id=..., email=..., invite_url=None, accepted=True)` を返す
     2. 未参加なら `POST /api/v2/tailnet/{tailnet}/user-invites` を実行し、`403`/`404` のときは例外ではなく `TailscaleInvite(id="", email=..., invite_url=None, accepted=False, manual_invite_required=True)` を返す（`5xx` 等は従来どおり `ExternalServiceError`）
3. `src/mlgate_core/usecases/users.py`:
   - `register()` で `invite = await tailscale.invite_user(normalized_email)` の結果を `RegisterResult`（`ts_invite_sent` / `ts_already_member` / `ts_manual_invite_required`）へ反映し、手動招待が必要な場合は `#ml-admin` へ明示通知する
4. `src/mlgate_core/render.py`:
   - `render_register_reply()` と `render_admin_user_registered(..., manual_invite_required: bool = False)` で既メンバー・自動招待済み・手動招待必要の 3 状態を明示表示する
5. `docs/operator-setup.md` / `CHANGELOG.md`:
   - OAuth スコープ要件（`policy_file` / `users` / `devices:core:read` / `devices:posture_attributes`）と手動招待フォールバック運用を同期する

### テスト観点

- `tests/mlgate_adapters/tailscale/test_tailscale_client.py`:
  - `GET /users` に既存メンバーがいる場合は `POST /user-invites` を呼ばず `accepted=True, manual_invite_required=False` を返すこと
  - `GET /users` に不在で `POST /user-invites` が `404` / `403` の場合は例外を投げず `accepted=False, manual_invite_required=True` を返すこと
  - 既存の `200` / `409` / `400` / `500` / 不正メールの契約維持
- `tests/mlgate_core/test_users.py` & `tests/mlgate_core/test_render.py`:
  - 既メンバー登録時・手動招待必要時の `RegisterResult` フィールド、`#ml-admin` 通知、および `render_register_reply` / `render_admin_user_registered` の出力内容

## 自動招待 API の調査結果と段階 2〜5 の実施結果

- **Tailscale 自動招待 API の調査結論**：
  - OAuth クライアント（`client_credentials`）は `users` スコープを付与しても `/user-invites` が 404（非対応）。
  - ユーザー紐づき個人 API キー（`tskey-api-...`）は最大 90 日で失効し、かつカスタムドメインなしの個人 Tailnet での外部ユーザー招待は管理画面（**Users → Invite external users**）が公式前提（自動プロビジョニングは Enterprise 向け SCIM）。
  - したがって、`GET /users` による既メンバー判定 → `POST /user-invites` 試行 → `403`/`404` 時は手動招待フォールバック＆`#ml-admin` 通知、という構成が最小リスクかつ将来 API 対応時も自動で動く最適解。
- **検証**：`just run`（pre-commit 全通過、pytest `452 passed, 10 skipped`、pyright `0 errors`）。
