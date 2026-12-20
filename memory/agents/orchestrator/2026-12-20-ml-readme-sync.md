# 2026-12-20: `#ml-readme` チャンネルへの利用者ガイド自動投稿・git 追従更新

## 目的

Discord 上に `#ml-readme` チャンネルを用意し、`docs/user-guide.md` の内容を自動で投稿・編集同期することで、git 更新に追従する常設の利用者ガイド導線を実現する。

## 段階 1: 計画

### 公開インターフェース

1. **コア型（`src/mlgate_core/types.py`）**
   - `GitSyncState`: `readme_markdown: str | None = None`, `readme_hash: str = ""` を追加
   - `ReadmeSyncResult(pages_synced: int, reposted: int, edited: int, unchanged: int, deleted: int = 0)` を追加
   - `Periodic5mResult`: `readme_sync: ReadmeSyncResult | None = None` を追加
2. **ポート（`src/mlgate_core/ports.py`）**
   - `Notifier` に `async def delete_message(self, channel: str, message_id: str) -> bool: ...` を追加（既存の `DiscordNotifier` / `MemoryNotifier` / `ConsoleNotifier` に実装済み、`FakeNotifier` / `_DelegatingNotifier` / `_RuntimeNotifier` にも揃える）
3. **純粋レンダラ（`src/mlgate_core/render.py`）**
   - `README_MAX_MESSAGE_LEN = 1900`
   - `render_readme_pages(markdown_text: str, *, env_tag: str = "") -> tuple[DiscordMessage, ...]`
     - ```` ```mermaid ... ``` ```` ブロックを除去
     - `## ` セクション単位で 1,900 文字以内に収まるよう結合・分割（超過時は段落 → 行 → 文字で安全分割し、コードブロック途中の分割も閉じ／再開する）
     - 全ページ `ephemeral=False, suppress_mentions=True`、最終ページに `env_tag` 適用
4. **ユースケース（`src/mlgate_core/usecases/status.py`, `src/mlgate_core/usecases/periodic.py`）**
   - `sync_readme_channel(markdown_text: str, *, registry: Registry, notifier: Notifier, clock: Clock, channel_id: str = "channel:readme", config: CoreConfig | None = None) -> ReadmeSyncResult`
     - `status_messages` テーブル（`channel_id = "channel:readme"`, `page_index = 0..N-1`）を再利用し、ページごとの SHA-256 ハッシュ比較で初回投稿・変更時編集・削除時再投稿・余剰ページ削除を行う
     - `notifier.send` が `None` を返した場合（`channel_readme` 未設定等）は DB へ書き込まず静かにスキップ
   - `run_5m_tasks(...)`: `git_state.readme_markdown` があれば毎回 `sync_readme_channel` を実行（変更なしならハッシュ一致で Discord API 呼び出し 0 回）
5. **設定・アダプタ・インストーラ**
   - `DiscordConfig.channel_readme: int | None = None`
   - `PathsConfig.user_guide_path: Path = Path("docs/user-guide.md")`（`config/prod.toml` は `"/etc/ml-gate/ml-infra/docs/user-guide.md"`）
   - `DiscordNotifier._channel_map["channel:readme"] = config.channel_readme`
   - `LocalGitSource(..., user_guide_path: Path | None = Path("docs/user-guide.md"))`: ファイルが存在すれば読み込み、`readme_markdown` / `readme_hash` を設定
   - `install.sh`: `unset_discord_env_vars`・`render_env`・`render_discord_env` に `MLGATE_DISCORD__CHANNEL_README` を追加

### テスト観点

- `tests/mlgate_core/test_render.py`: `render_readme_pages` の Mermaid 除去・2,000 文字上限・コードブロック分割・`env_tag`・実ファイル `docs/user-guide.md` の検証
- `tests/mlgate_core/test_periodic.py`: `run_5m_tasks` 経由での `#ml-readme` 初回投稿・無変更スキップ・差分編集・手動削除後再投稿・ページ減少時削除・未設定チャンネル時スキップ
- `tests/mlgate_adapters/git/test_git_adapters.py`: `LocalGitSource` の `user_guide_path` 読み込み・ハッシュ変化・不在時 `None`
- `tests/mlgate_adapters/notify/test_notifiers.py`: `DiscordNotifier` の `"channel:readme"` ルーティング
- `tests/test_install_sh.py`: `MLGATE_DISCORD__CHANNEL_README` テンプレートとプロファイル切替

### 設計境界

- `src/mlgate_core/` は標準ライブラリのみ（`re` / `hashlib` / `json`）で完結し、ファイル I/O や `discord` に依存しない。

## 段階 2〜5 の実施結果・自己レビュー

- **段階 2（テスト実装）**: `test_render.py` / `test_periodic.py` / `test_git_adapters.py` / `test_notifiers.py` に仕様テストを先行追加して red を確認。
- **段階 3（機能実装）**: `render_readme_pages`・`sync_readme_channel`・`run_5m_tasks`・`LocalGitSource`・`DiscordNotifier`・`DiscordConfig`・`PathsConfig`・`config/prod.toml`・`install.sh` を実装。
- **段階 4（自己レビュー）**:
  - `LocalGitSource` の `user_guide_path` 解決で `_resolve_repo_subpath` を使うと、`repo_dir` 内にファイルが無いときに `cwd` の別リポジトリファイルを誤って拾うバグを単体テストで検出し、`repo_dir` 基準の厳密解決に修正。
  - 実ファイル `docs/user-guide.md` が見出し単位で 8 ページ（すべて 1,900 文字以内、Mermaid 除去済み）に分割されることを確認。
- **段階 5（ドキュメント）**: `docs/operator-setup.md`・`docs/user-guide.md`・`specs/05_discord_spec.md`・`CHANGELOG.md` を同期し、`just run` 全通過を確認。

## 追記: Discord `#ml-readme` の最小化（GitHub 詳細ガイドへ誘導）

- Discord `#ml-readme` には長文の 8 ページ分割ではなく、最小限の 1 メッセージ（[`docs/discord-readme.md`](../../../docs/discord-readme.md)）だけを投稿し、詳細手順は GitHub 上の [`docs/user-guide.md`](../../../docs/user-guide.md) へ誘導する方針に変更。
- `PathsConfig.user_guide_path`・`LocalGitSource` 既定値・`config/prod.toml` を `docs/discord-readme.md` へ切替え、1 メッセージ（1,900 文字以内）＆ GitHub URL を含むことを単体テストで検証。
