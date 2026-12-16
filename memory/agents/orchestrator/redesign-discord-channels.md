# Discord チャンネル設計の見直し（#ml-general 統合・#ml-status インタラクティブ化）

作成日: 2026-12-15
ブランチ: `feature/2026-12-15/redesign-discord-channels`

## 段階 1: 計画

### 背景と目的

- Discord の権限仕様上、`Send Messages` を拒否したチャンネルでは `Use Application Commands` が許可されていてもスラッシュコマンドが打てないため、`#ml-status` で `/status` を直接実行できなかった。
- `#ml-commands` に「コマンド実行・案内・質問・DM 不可時通知」が混在し、普通のテキストやり取りをするチャンネルが独立していなかった。
- ユーザー合意の方針:
  1. `#ml-status`: 案 A（`Send Messages` 許可 ＋ Bot が人間の通常発言を自動削除 ＋ 常設ボードに永続 UI コンポーネントを配置、全スラッシュコマンド許可）
  2. チャンネル構成: 案 1（`#ml-commands` を `#ml-general` に置き換えて統合する 5 チャンネル構成）
  3. DM 拒否時のフォールバック: 同期コマンド応答時は本人にしか見えない ephemeral 返信で警告し（パブリック投稿しない）、Interaction が存在しないバックグラウンド／他者操作由来の DM 拒否時のみ Discord API の制約上 `#ml-general` に中身なしの最小メンションを出す。

### 公開インターフェースの変更

1. **`src/mlgate_adapters/config.py`**
   - `DiscordConfig.channel_commands: int | None` を廃止し、`DiscordConfig.channel_general: int | None = None` に変更（0.x のため互換シムなし）。
   - 対応環境変数: `MLGATES_DISCORD__CHANNEL_GENERAL`。
2. **`src/mlgate_core/types.py`**
   - `Notification`: `fallback_on_dm_block: bool = True` フィールドを追加。
   - `RequestMachineOutcome`: `dm_blocked: bool = False` フィールドを追加。
   - `DesktopMachineOutcome`: `dm_blocked: bool = False` フィールドを追加。
3. **`src/mlgate_core/render.py`**
   - `render_status_board_page(...)`: 常設ボードに以下を付与する。
     - ActionRow 1: `ButtonSpec(label="自分のマシン", custom_id="board:mine", style="secondary")`
     - ActionRow 2（`entries` 非空時）: `SelectMenuSpec(custom_id=f"board:detail:{page}", placeholder="詳細を見るマシンを選択", options=...)`
   - `render_request_reply(...)` / `render_desktop_reply(...)`: `dm_blocked=True` の結果が含まれるとき、ephemeral 返信内に DM 受信設定の警告を追記する。
4. **`src/mlgate_core/usecases/status.py`**
   - `_board_message_hash(msg)`: `components` もハッシュ対象に含める。
5. **`src/mlgate_core/usecases/occupancy.py`**
   - `request_machines`: 本人宛 `tailscale_invite` / `desktop_credentials` DM を `fallback_on_dm_block=False` で送信し、失敗（`send(...) is None`）時は `outcome.dm_blocked = True` を記録する。
   - `desktop_control`: 実行者本人宛の `desktop_credentials` DM は `fallback_on_dm_block=False` で送信し、失敗時は `outcome.dm_blocked = True` を記録する。他者（管理者代行等）宛は `fallback_on_dm_block=True` のまま維持。
6. **`src/mlgate_adapters/notify/discord_notifier.py` & `src/mlgate_adapters/notify/memory.py`**
   - 論理チャンネル `"channel:commands"` を `"channel:general"` に変更。
   - DM 送信失敗時、`notification.fallback_on_dm_block` が `True` の場合のみ `"channel:general"` へフォールバック投稿する。
7. **`src/mlgate_adapters/discord/views.py`**
   - 永続コンポーネント（`DynamicItem`）を追加:
     - `StatusBoardMineButton`（`template=r"^board:mine$"`）: 押下者に `get_status_list(actor, "mine")` を ephemeral + `StatusView` で返す。
     - `StatusBoardDetailSelect`（`template=r"^board:detail:(?P<page>\d+)$"`）: 選択マシンに対して `get_status_detail(actor, machine_name)` を ephemeral + `StatusView` で返す。
     - `StatusBoardView(discord.ui.View)`（`timeout=None`）: `render_status_board_page` のコンポーネントを組み立てる。
   - `InteractiveViewFactory.__call__`: `custom_id` が `"board:"` 始まりのメッセージに対して `StatusBoardView` を返す。
8. **`src/mlgate_adapters/discord/bot.py`**
   - `setup_hook`: `StatusBoardMineButton`、`StatusBoardDetailSelect` を `add_dynamic_items` に登録。
   - `on_message(self, message: discord.Message) -> None`: `channel_status` における非 Bot（`not message.author.bot`）メッセージを自動削除（`NotFound` 無視、`Forbidden`/`HTTPException` は warning ログ）。

### 実装ステップ

1. 段階 2（テスト実装）: 上記すべての振る舞いをカバーするテストを `tests/` に先行実装し、期待通り red になることを確認する。
2. 段階 3（機能実装）: `src/` を実装し、`just run` を green にする。
3. 段階 4（リファクタリング＆外部レビュー）: `code-reviewer` サブエージェントに差分レビューを依頼し、指摘を反映して `just run` を再確認する。
4. 段階 5（ドキュメント同期）: `specs/05_discord_spec.md`、`specs/04_status_spec.md`、`specs/12_user_guide.md`、`docs/operator-setup.md`、`CHANGELOG.md` を更新し、`just run` を最終実行する。
5. コミット・PR 作成・マージ。

### テスト観点

- `tests/mlgate_adapters/test_config.py`: `MLGATES_DISCORD__CHANNEL_GENERAL` が読み込まれ、廃止した `channel_commands` は `extra="forbid"` で拒否されること。
- `tests/mlgate_adapters/notify/test_notifiers.py`:
  - `MemoryNotifier` / `DiscordNotifier` で `fallback_on_dm_block=True` の DM 拒否時に `channel:general` へ秘密情報なしのフォールバックが飛ぶこと。
  - `fallback_on_dm_block=False` の DM 拒否時に `channel:general` へ投稿されず `None` が返ること。
- `tests/mlgate_core/test_render.py`:
  - `render_status_board_page` が `board:mine` ボタンと `board:detail:<page>` セレクトメニューを出力すること（マシン 0 台時はセレクトなし）。
  - `render_request_reply` / `render_desktop_reply` が `dm_blocked=True` のときに DM 設定警告を含めること。
- `tests/mlgate_core/test_occupancy.py`（または該当コアテスト）:
  - DM ブロック状態のユーザーが `/request`（初回 Tailscale 招待・`desktop=True`）・`/desktop on` を実行したとき、`channel:general` にフォールバック投稿されず `outcome.dm_blocked is True` になること。
- `tests/mlgate_core/test_status.py`（または該当コアテスト）:
  - `sync_status_board` のハッシュがコンポーネント変化を検知すること。
- `tests/mlgate_adapters/discord/test_discord.py`:
  - `InteractiveViewFactory` が `render_status_board_page` から `timeout=None` の `StatusBoardView` を生成すること。
  - `StatusBoardMineButton` 押下で ephemeral の `mine` 一覧が返り、元ボードは書き換わらないこと。
  - `StatusBoardDetailSelect` 選択で ephemeral のマシン詳細が返り、元ボードは書き換わらないこと。
  - ロールなしユーザーの操作時は ephemeral エラーが返ること。
  - `MlgateDiscordBot.on_message` が `#ml-status` の人間発言を削除し、Bot 自身の発言や `#ml-general` の発言は削除しないこと、`Forbidden` / `NotFound` で例外送出しないこと。

### リスクと対策

- **Discord API 制約（非同期 DM 失敗時の ephemeral 不可）**: バックグラウンド通知では Interaction が存在しないため、仕様書と完了報告に明記し、同期コマンド時の DM 失敗は確実に ephemeral で本人にだけ通知する。
- **Bot 権限不足（`Manage Messages` 未付与）**: `on_message` で `discord.Forbidden` を捕捉して warning ログに留め、他機能への波及を防ぐ。`docs/operator-setup.md` の Bot 招待権限と権限マトリクスに `Manage Messages` を明記する。
- **既存テストの更新**: `channel_commands` / `channel:commands` を参照している既存テスト（`test_notifiers.py`, `test_discord.py`）を `channel_general` / `channel:general` に更新する。

## 段階 2–3: テスト実装・機能実装の記録

- 先行テスト（段階 2）で 3 件のテスト記述ミスを段階 3 の実行で発見・修正した（期待値を緩めたのではなくテスト自身のバグ修正）:
  - `tests/mlgate_core/test_render.py`: 既存の `render_register_reply` の文言（「ダイレクトメッセージを受け取れる設定」）と統一。
  - `tests/mlgate_core/test_occupancy.py`: 管理者の他者向け `/desktop on` テストで `admin=True` 引数を明示。
  - `tests/mlgate_adapters/discord/test_discord.py`: `discord.py 2.7.1` の `Select.values` は `_refresh_state(interaction, {"values": [...]})` を経由して `ContextVar` を更新するため、テストも実際のディスパッチ経路と同一の `_refresh_state` 呼び出しに修正。
- 段階 3 ゲート `just run` 通過（521 passed / 16 skipped / pyright 0 errors）。

## 段階 4: 独立レビューとリファクタリングの記録

`code-reviewer` の指摘（must-fix 1 / should-fix 3 / nit 4）をすべて反映した:
- must-fix #1: `request_machines` で `first_time` / `ts_invite_sent` / `dm_blocked` を `try:` 前に初期化し、`not res.ok` 経路・例外経路でも `dm_blocked` を欠落させず引き継ぐように修正。
- should-fix #1: `StatusBoardMineButton.callback` と `StatusBoardDetailSelect.callback` に `await interaction.response.defer(ephemeral=True)` を追加し 3 秒タイムアウト（`10062`）を防止。
- should-fix #2: `release_machines` で占有者本人の同期操作により `handover` が発生した際、本人宛 DM を `fallback_on_dm_block=False` とし `ReleaseMachineOutcome.dm_blocked` と `render_release_reply` で ephemeral 警告を返すように統一。
- should-fix #3: `tests/mlgate_core/test_status.py` に旧形式ハッシュ（コンポーネントなし）からの更新検知テストを追加。
- nit #1–#4: `conftest.py` の不要な `getattr` 削除、`StatusBoardDetailSelect` の未使用 `self._page` 削除、`render_request_reply` / `render_desktop_reply` の `dm_blocked=True` 時の文言整合、`test_discord.py` の ignore 理由コメント・ロールなし select 拒否・`channel_status=None` テスト追加。

## 段階 5: ドキュメント同期

- `specs/05_discord_spec.md`、`specs/04_status_spec.md`、`specs/12_user_guide.md`、`docs/operator-setup.md`、`CHANGELOG.md` を `#ml-general`・`#ml-status`（送信許可＋通常発言自動削除＋常設永続 UI）・DM 拒否時（同期 ephemeral / 非同期 `#ml-general`）に同期。
- `code-reviewer` の最終 verdict: `approve`。
