# Discord チャンネル設計の見直し（#ml-general 統合・#ml-status インタラクティブ化）レビュー

## verdict: approve

初回レビューの must-fix 1 件・should-fix 3 件・nit 4 件すべてが適切に解消されており、新たな指摘はありません。

## must-fix

なし

## should-fix

なし

## nit

なし

## 初回指摘の解消確認

- **must-fix #1** (`src/mlgate_core/usecases/occupancy.py`): `request_machines` で `first_time` / `ts_invite_sent` / `dm_blocked` を `try:` 前に初期化し、`not res.ok`・正常終了・`except Exception` の全経路で引き継ぐよう修正済み。`tests/mlgate_core/test_occupancy.py` で拒否時の保持を検証済み。
- **should-fix #1** (`src/mlgate_adapters/discord/views.py`): `StatusBoardMineButton.callback` / `StatusBoardDetailSelect.callback` の双方で `await interaction.response.defer(ephemeral=True)` を先頭に追加済み。`tests/mlgate_adapters/discord/test_discord.py` で `deferred is True` および `followup.sent` を検証済み。
- **should-fix #2** (`src/mlgate_core/usecases/occupancy.py`, `src/mlgate_core/types.py`, `src/mlgate_core/render.py`): `release_machines` で実行者本人宛の `handover` DM も `fallback_on_dm_block=False` + `ReleaseMachineOutcome.dm_blocked` + `render_release_reply` の ephemeral 警告に統一済み。
- **should-fix #3** (`tests/mlgate_core/test_status.py`): 旧ハッシュからの `sync_status_board` による編集・コンポーネント付与を検証済み。
- **nit #1–#4**: `tests/mlgate_core/conftest.py` の `getattr` 除去、`StatusBoardDetailSelect` の未使用 `self._page` 削除、`render_request_reply` / `render_desktop_reply` の `dm_blocked=True` 時文言整合、`tests/mlgate_adapters/discord/test_discord.py` の理由コメント・ロールなし select 拒否・`channel_status=None` テスト追加をすべて確認済み。

## 検証結果

- `docker exec ml-infra-dev-1 just run`: **pass**（pre-commit 全フック通過 / pytest 521 passed, 16 skipped / pyright 0 errors）
