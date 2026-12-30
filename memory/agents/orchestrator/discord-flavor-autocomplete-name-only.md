# 計画・作業記録: Discord flavor autocomplete で Flavor 名のみを返す

## 段階 1: 計画

### 要件

- Discord の `/request` で `flavor` を Tab 補完したとき、カッコ内のディスクリプション（例: `4060-1 (VRAM 8GB, rtx-4060x1, 32c/56GB)`）ではなく、単に Flavor 名（例: `4060-1`）だけが入力され、そのまま利用されるようにする。

### 原因と設計判断

- Discord クライアントの Slash Command Autocomplete 仕様上、候補を Tab／クリックで選択すると入力欄には `app_commands.Choice.name` がそのまま挿入される。
- 現在 `src/mlgate_adapters/discord/commands.py` の `_flavor_choices()` は `Choice(name=f"{fname} ({vram_part}{gpu_desc}, {fdef.vcpus}c/{fdef.ram_gb}GB)", value=fname)` を返しているため、Tab 補完でカッコ内の説明文まで入力欄に入ってしまう（クライアント操作によっては説明付き文字列がそのまま送信され `ValidationError` になることもある）。
- 対策: `_flavor_choices()` が返す `app_commands.Choice` を `Choice(name=fname, value=fname)` に変更する。
  - `/request` と `/start` は共通の `_flavor_choices()` を使用しているため、両コマンドで一貫して Flavor 名のみが補完される。
  - 合計 VRAM 量の確認は引き続き `#status` 常設ボード・`/status`・`/status <node>` で提供されるため、VRAM 計算ロジック（`mlgate_core.machines.flavor_total_vram_gb`）自体は変更しない。
  - `src/mlgate_adapters/discord/commands.py` で不要になる `flavor_total_vram_gb` の import を削除する。
  - 他の autocomplete（`_vm_choices`、`ac_status_target` 等）は要求スコープ外のため変更せず、必要なら後続確認事項としてユーザーに提示する。

### 公開インターフェース

- `mlgate_adapters.discord.commands.register_commands(tree: app_commands.CommandTree, runtime: RuntimeContainer) -> None`（シグネチャ変更なし）
- Discord スラッシュコマンドの autocomplete 契約:
  - `/request` の `flavor` autocomplete: 各候補が `app_commands.Choice(name=<flavor_name>, value=<flavor_name>)` を返し、カッコ付きディスクリプションを含まないこと。
  - `/start` の `flavor` autocomplete: 対象 VM 所属ノードで許可・収容可能な Flavor について `app_commands.Choice(name=<flavor_name>, value=<flavor_name>)` を返すこと。

### テスト観点

1. `/request` の `flavor` autocomplete が返す各 `Choice` の `name` と `value` が Flavor 名と完全一致し、カッコや VRAM・スペック説明を含まないこと。
2. Flavor 名の部分文字列によるフィルタリングが機能し、説明文字列（例: `80GB`）ではマッチしないこと。
3. `/request` の `flavor` autocomplete が返した `Choice.name` をそのまま `/request` コマンドに渡して VM 作成（または予約）が成功すること。
4. `/start` の `flavor` autocomplete でも同様に、対象 VM の物理ノードで許可・収容可能な Flavor 名のみが `name == value == <flavor_name>` として返ること。

### リスク・確認事項

- `/request`・`/start` の補完候補から VRAM・スペック表記が消えるが、`#status` / `/status` / `/status <node>` で確認できるため運用上の支障は小さい。
- 他コマンド（`/shutdown` 等の VM 補完や `/status` の target 補完）にもカッコ付きラベルがあるが、今回の要求範囲（`flavor` 補完）に絞り、最後にユーザーへ要否を確認する。

## 段階 4: リファクタリング・自己レビュー

- `git diff` を通しで確認し、全行がユーザー要求に直接トレース可能であることを確認。
- 設計境界（`mlgate_core` 非改変）、カプセル化（`_flavor_choices` 非公開維持）、テストの公開インターフェース検証（Discord コマンドツリー経由）、未使用 import（`flavor_total_vram_gb`）の除去を確認。追加の整理点なし。

## 段階 5: ドキュメント更新

- `specs/04_status_spec.md`: `/request`・`/start` の `flavor` 補完候補は Flavor 名のみ返す仕様へ更新。
- `docs/user-guide.md`: `/request` の `flavor` 引数説明を現状に同期（合計 VRAM は `#status` / `/status` で確認）。
- `CHANGELOG.md`: `## [Unreleased]` の `Added` 記述の整合を取り、`Fixed` に今回の修正を追記。

---

## 追補（段階 1: 計画）— 全 Discord autocomplete の ID 値統一

### 追加要件

- ユーザー方針: 表示用の名前にはディスクリプションを含めてもよいが、補完（autocomplete）は表示とは分離し、ID 的な値をメイン（そのまま `Choice(name=value, value=value)`）で使うように統一する。

### 設計判断

- `src/mlgate_adapters/discord/commands.py` の `_match_choices(values: Sequence[str], current: str) -> list[app_commands.Choice[str]]` へシグネチャを変更し、全 autocomplete 候補が構造的に `Choice(name=val[:100], value=val[:100])`（ID 値のみ）になることを保証する。
- 対象となる全 autocomplete ハンドラ:
  - `_flavor_choices`（`/request`, `/start`）: `fname`
  - `_vm_choices`（`/shutdown`, `/start`, `/extend`, `/clone`, `/rename`, `/destroy`, `/desktop`）: `vm.name`
  - `_scope_choices`（`/config list|set|reset`）: `*`, `flavor:<fname>`, `node:<nname>`
  - `ac_key_remove`（`/key remove`）: `k.fingerprint`
  - `ac_status_target`（`/status`）: `mine`, `config`, `users`（管理者のみ）, `node.name`
  - `ac_delete_user` / `ac_restore_user`（`/delete`, `/restore`）: `u.username`
  - `ac_maintenance_node`（`/maintenance`）: `n.name`
  - `ac_config_set_key` / `ac_config_reset_key`（`/config set|reset`）: 設定キー名 `k`
- `#status` ボード・`/status`・`/status <node>`・`StatusBoardView` の SelectOption など表示専用 UI には引き続きディスクリプションを残す。

### 追加テスト観点

1. `/rename`（および代表 VM コマンド `/shutdown`・`/start`）の VM 補完が `Choice(name=vm.name, value=vm.name)` を返すこと。
2. `/status target` 補完が `mine` / `config` / `users`（管理者） / ノード名を説明なしの ID 値のみで返すこと。
3. `/key remove` 補完が鍵コメントではなく `fingerprint` のみを返すこと。
4. `/maintenance node` 補完が状態カッコなしのノード名のみを返すこと。
5. `/config list|set|reset` の `key` / `scope` 補完が既定値や `(全体)` 説明なしのキー名・スコープ文字列（`*`, `flavor:<name>`, `node:<name>`）のみを返すこと。
6. `/delete` / `/restore` のユーザー補完が `username` のみを返すこと。

## 追補（段階 4・5: 自己レビューとドキュメント更新）

- `_match_choices(values: Sequence[str], current: str)` へ簡素化し、すべての autocomplete ハンドラで `(value, value)` の重複と説明付きラベル構築を削除。構造的に ID 値のみ返ることを保証した。
- `specs/05_discord_spec.md` §1 に「補完候補は ID 的な値のみを返し、一覧・詳細表示の説明付き表記とは分離する」方針を追記し、`specs/04_status_spec.md`・`CHANGELOG.md` を同期した。
