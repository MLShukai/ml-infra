# 計画・作業記録: Flavor の合計 VRAM 表示 & 全ユーザー向け現在設定閲覧

## 段階 1: 計画

### 要件

1. Flavor の隣に合計 VRAM 量を表示する
2. ドキュメントに VM 数上限が `5` とハードコードされているのを解消し、すべてのユーザーが現在の設定を閲覧できるようにする

### 設計判断

- **Flavor 合計 VRAM の計算と表示場所**:
  - `mlgate_core.machines.flavor_total_vram_gb(flavor, gpu_types) -> int | None` を追加し、単一・複数・異種混在 GPU の合計 VRAM（GiB）を一元計算する。
  - 表示対象:
    1. `#status` 常設ボードおよび `/status` の `利用可能な枠 (Flavor)` 行（例: `4060-2 (VRAM 16GB)`）
    2. `/request`・`/start` の `flavor` autocomplete 候補（例: `4060-2 (VRAM 16GB, rtx-4060x2, 32c/56GB)`）
    3. `/status <node>` の `許可 Flavor` 欄（例: `4060-2 (VRAM 16GB)`）
- **全ユーザー向け設定閲覧の入口**:
  - `docs/operator-setup.md` の通り本番 Discord サーバーでは `/config` グループ自体を `ml-admin` 限定にする運用であり、Discord の Integration Permissions はトップレベルコマンド単位のため `/config list` だけ開放しても本番で機能しない。
  - 既存の全ユーザー共通コマンド `/status` に `config` セレクタ（`/status config`）を追加し、あわせて `#status` 常設ボードの 1 行目に［現在の設定］ボタン（`custom_id="board:config"`）を配置する。CLI も `mlgatectl status config` でそのまま対応する。
  - 全体設定（`*` 解決済み）に加え、Flavor / ノード別の個別上書き（`scope != "*"`）も併記する。秘密情報は含まれない。Prometheus には依存しない。

### 公開インターフェース

- `mlgate_core.machines.flavor_total_vram_gb(flavor: FlavorDef, gpu_types: Mapping[str, GpuTypeDef]) -> int | None`
- `mlgate_core.types.StatusListResult`:
  - `mode: Literal["cluster", "mine", "users", "config"]`
  - `available_flavor_vram_gb: dict[str, int] = field(default_factory=dict[str, int])`
  - `config_items: tuple[ResolvedSetting, ...] = ()`
  - `config_overrides: tuple[SettingRecord, ...] = ()`
- `mlgate_core.types.StatusDetailResult`:
  - `allow_flavor_vram_gb: dict[str, int] = field(default_factory=dict[str, int])`
- `mlgate_core.render.render_status_board_page(..., available_flavor_vram_gb: Mapping[str, int] | None = None, ...)`
- `mlgate_adapters.discord.views.StatusRefreshButton` template: `r"^status:(?:(?:refresh|page):(?:all|mine|users|config):\d+|detail:.+)$"`
- `mlgate_adapters.discord.views.StatusBoardView`: `board:config` 永続ボタン追加

### テスト観点

1. `tests/mlgate_core/test_machines.py`: `flavor_total_vram_gb` の単一・複数・異種混在・未知 GPU ケース
2. `tests/mlgate_core/test_status.py`: `available_flavor_vram_gb` / `allow_flavor_vram_gb`、`/status config` の権限・解決値・個別上書き・Prometheus 障害耐性
3. `tests/mlgate_core/test_render.py`: ボード・`/status`・`/status <node>` の VRAM 表示、`board:config` ボタン、`/status config` のレンダリング契約
4. `tests/mlgate_adapters/discord/test_discord.py`: `/request`・`/start` の flavor autocomplete、`/status config` コマンド・autocomplete・`board:config` 永続ボタン・`StatusRefreshButton`
5. `tests/mlgate_adapters/cli/test_cli.py`: `mlgatectl status config`（一般ユーザー `--as` 含む）

## 段階 4: 自己レビュー・リファクタリング

- `views.py`: `_reply_board_mine` と `_reply_board_config` の重複を `_reply_board_status_list` へ統合。
- `status.py`: `mode == "config"` で `registry.list_settings()` から既に解決済みの `vm.max_per_user` をそのまま `vm_limit` に使い、余分な DB クエリを削減。
- 設計境界・カプセル化・秘密情報隔離・テスト品質を確認済み（問題なし）。

## 段階 5: ドキュメント更新

- `docs/discord-readme.md` / `docs/user-guide.md` / `specs/12_user_guide.md`: ハードコードされていた VM 上限 `5 台` や期間既定値の直書きを見直し、`/status config`・`#status` ［現在の設定］ボタンへの案内に更新。
- `specs/04_status_spec.md` / `specs/05_discord_spec.md`: Flavor 合計 VRAM 表示と `/status config`・［現在の設定］ボタンの仕様を追記。
- `CHANGELOG.md`: `## [Unreleased]` に追記。
