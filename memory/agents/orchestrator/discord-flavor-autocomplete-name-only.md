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
