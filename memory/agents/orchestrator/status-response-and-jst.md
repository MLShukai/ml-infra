# ステータス無応答・取得時刻 UTC ずれ修正 記録

作成日: 2026-12-24
ブランチ: `fix/2026-12-24/status-response-and-jst`

## 段階 1: 計画

### 事象

Discord の `#ml-status` / `/status` 表示で以下が発生している。

1. `ML Gate Dev アプリ — 午後9:55` のステータス表示に対し、フッターが `取得: 12:55`（UTC のまま）になっている
2. ステータス操作時に `ML Gate Devは時間内に応答しませんでした` と表示され応答しない

### 原因分析

1. **取得時刻の UTC 固定表示 (`src/mlgate_core/render.py`)**:
   - `render_status_board_page`・`render_status_list`（`mine` / `users` / `cluster`）・`render_status_detail` の 5 箇所すべてで UTC の `collected_at` をそのまま `strftime('%H:%M')` している
2. **コンポーネント / モーダルの `defer` で `thinking=True` 欠落 (`src/mlgate_adapters/discord/views.py`, `modals.py`)**:
   - `_reply_board_mine`・`_reply_board_detail`・`RegisterModal.on_submit` が `interaction.response.defer(ephemeral=True)` を呼んでいるが、`discord.py` では `InteractionType.component` / `modal_submit` の既定が `thinking=False`（`DEFERRED_UPDATE_MESSAGE`）のため `ephemeral=True` が無視され、後続の ephemeral followup と不整合になる
3. **`StatusRefreshView` の短期タイムアウトと非永続性 (`src/mlgate_adapters/discord/views.py`, `bot.py`)**:
   - `timeout=300.0`（5 分）かつ `DynamicItem` 未対応のため、5 分経過または Bot 再起動後に `/status`・`[自分の VM]`・ノード詳細の `[更新]`・ページ送り・ノード選択を押すと無応答になる
4. **`run_5m_tasks` の同期 I/O によるイベントループ停止 (`src/mlgate_core/usecases/periodic.py`)**:
   - `git_source.fetch_and_check()` が `subprocess.run` (`git fetch` / `git pull`) と同期 `httpx.Client(timeout=10.0)` をイベントループ上で直接実行しており、5 分周期（例: 21:55）に重なると Discord Interaction の 3 秒 ACK 期限を超過する
5. **未捕捉例外時のフェイルセーフ欠如 (`src/mlgate_adapters/discord/bot.py`, `views.py`)**:
   - `CommandTree.on_error` と `StatusBoardView` / `StatusRefreshView` の `on_error` が未設定で、予期せぬ例外時に無応答になる

### 公開インターフェース・変更範囲

- `src/mlgate_core/render.py`:
  - 内部ヘルパー `_format_collected_time(dt: datetime) -> str` を追加し、JST (`UTC+9`) へ変換して `HH:MM JST` 形式で出力する
- `src/mlgate_core/usecases/periodic.py`:
  - `run_5m_tasks` で `await asyncio.to_thread(git_source.fetch_and_check)` を使用する（`GitSource` Protocol シグネチャ不変）
- `src/mlgate_adapters/discord/views.py` & `__init__.py`:
  - `StatusRefreshButton` (`DynamicItem[Button]`)・`StatusRefreshSelect` (`DynamicItem[Select]`) を追加し公開
  - `StatusRefreshView` の既定 `timeout` を `900.0` に変更し、`StatusRefreshButton` / `StatusRefreshSelect` を配置
  - `_reply_board_mine` / `_reply_board_detail` で `defer(ephemeral=True, thinking=True)` を呼ぶ
  - `StatusBoardView` / `StatusRefreshView` に `on_error` を実装し、空選択でも確実に `defer()` で ACK する
- `src/mlgate_adapters/discord/modals.py`:
  - `RegisterModal.on_submit` で `defer(ephemeral=True, thinking=True)` を呼ぶ
- `src/mlgate_adapters/discord/bot.py`:
  - `_register_persistent_views` に `StatusRefreshButton`, `StatusRefreshSelect` を追加登録
  - `self._tree.on_error` に未応答時の ephemeral エラー返信ハンドラを設定

### テスト観点

- `tests/mlgate_core/test_render.py`: UTC→JST 変換（`12:55 UTC` → `取得: 21:55 JST`、日付跨ぎ `16:05 UTC` → `取得: 01:05 JST`）を 5 つの status render 関数で検証
- `tests/mlgate_adapters/discord/test_discord.py`:
  - `board:mine` / `board:detail:0` / `RegisterModal` の `defer(ephemeral=True, thinking=True)` 呼び出し契約
  - `StatusRefreshButton` / `StatusRefreshSelect` の再起動後 `from_custom_id` 復元と実行（`all` / `mine` / `users` / `page` / `detail` / `select`）
  - `MlgateDiscordBot.tree.on_error` による未応答 Interaction への ephemeral エラー返信
- `tests/mlgate_core/test_periodic.py`:
  - `run_5m_tasks` が `git_source.fetch_and_check` をイベントループ外スレッドで実行すること

### リスク

- `StatusRefreshView` で `DynamicItem` を使用すると `ViewStore` は `_dynamic_items` 経由でディスパッチするため、同一 `View` 上での二重実行が起きないことをテストで確認する
- `specs/04_status_spec.md` や既存テストに `取得:` の形式依存がないか確認済み（既存テストに形式依存なし）

## 段階 2〜5 実施・自己レビュー結果

- **段階 2（テスト実装）**: `tests/mlgate_core/test_render.py`・`tests/mlgate_core/test_periodic.py`・`tests/mlgate_adapters/discord/test_discord.py` に先行テストを追加し、すべて期待どおりの red を確認
- **段階 3（機能実装）**: `render.py`・`periodic.py`・`views.py`・`modals.py`・`bot.py`・`__init__.py` を修正し、`just run` が green になった
- **段階 4（自己レビュー）**:
  - `git diff origin/main` を通しで確認。不要になった `_CallbackSelect` / `_add_specs_to_view` / `SelectMenuSpec` の import を削除済み
  - `discord.py` の `ViewStore` 経由で `StatusRefreshButton` / `StatusRefreshSelect` が二重ディスパッチされないこと（1 件の操作につき 1 回のみ発火すること）を実機相当のペイロードで確認
  - `mlgate_core` の設計境界違反なし（`tests/test_layers.py` 通過）
- **段階 5（ドキュメント）**: `specs/04_status_spec.md` と `CHANGELOG.md` を同期
