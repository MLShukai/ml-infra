# show-custom-resource-limits 開発記録

## 段階 1: 計画

### 要件

- カスタム Flavor（`vcpus` / `ram_gb` の任意指定）を使う際に、割り当て可能な最大メモリ量や最大コア数（および現在の空き計算リソース）が利用者に分かるように表示する。
- 既存の autocomplete 方針（`specs/05_discord_spec.md` §1: 補完候補は説明文を含めない ID 値のみ）は維持し、表示専用 UI とエラーメッセージで上限を明示する。

### 公開インターフェース

1. `src/mlgate_core/scheduler.py`:
   - `node_allocatable_limits(node: Node, settings: Sequence[SettingRecord] = (), *, flavor: str | None = None, host_reserved_ram_gb: int = 4) -> tuple[int, int]`
   - `node_free_allocatable_resources(node: Node, running_vms: Sequence[Vm], flavors: Mapping[str, FlavorDef], settings: Sequence[SettingRecord] = (), *, flavor: str | None = None, host_reserved_ram_gb: int = 4) -> tuple[int, int]`
   - `flavor_max_allocatable_resources(flavor: FlavorDef, nodes: Sequence[Node], settings: Sequence[SettingRecord] = (), *, host_reserved_ram_gb: int = 4) -> tuple[int, int] | None`
2. `src/mlgate_core/types.py`:
   - `FlavorResourceLimit(name, vram_gb, default_vcpus, default_ram_gb, max_vcpus, max_ram_gb)` 追加
   - `NodeStatusEntry`: `free_vcpus: int = 0`, `max_vcpus: int = 0`, `free_ram_gb: int = 0`, `max_ram_gb: int = 0` 追加
   - `StatusListResult`: `flavor_limits: tuple[FlavorResourceLimit, ...] = ()` 追加
   - `StatusDetailResult`: `free_vcpus: int = 0`, `max_vcpus: int = 0`, `free_ram_gb: int = 0`, `max_ram_gb: int = 0` 追加
3. `src/mlgate_core/usecases/status.py` / `src/mlgate_core/render.py`:
   - `#status`・`/status` の各ノード行に `空き <free>/<max>c・<free>/<max>GB` を表示（インベントリ未取得ノードでは非表示）
   - `/status <node>` の「計算リソース予約状況」に空き（`host_reserved_ram_gb` 控除済み）と 1VM 上限を表示
   - `/status config`（および `#status` の［現在の設定］ボタン）に「Flavor ごとのカスタム割当上限（既定 / 1VM 最大）」を表示
4. `src/mlgate_core/usecases/vms.py`:
   - `/request`・`/start`・`/change` のハードウェア上限超過／稼働中空き不足エラーに実際の割当可能最大 vCPU・RAM（または現在の空き）を併記
5. `src/mlgate_adapters/discord/commands.py`:
   - `/request`・`/start`・`/change` の `vcpus` / `ram_gb` パラメータ説明文に `/status`・`/status config` で上限確認できる旨を追記（autocomplete は ID 値のみ維持）

### テスト観点

- `tests/mlgate_core/test_scheduler.py`:
  - `node_allocatable_limits` が `host_reserved_ram_gb` および `vm.max_vcpus`/`vm.max_ram_gb`（global / flavor / node スコープ）を反映し、インベントリ未取得時は `(0, 0)` を返すこと
  - `node_free_allocatable_resources` が稼働 VM 消費分（カスタム `vcpus`/`ram_gb` 含む）と 1VM 上限キャップの両方を反映すること
  - `flavor_max_allocatable_resources` が `allow_flavors`・GPU 構成・`retiring`/`retired` 除外・`vm.max_*` スコープを反映してクラスタ内の最大割当可能値を返すこと
- `tests/mlgate_core/test_status.py` / `tests/mlgate_core/test_render.py`:
  - `/status`・`#status` ボードにノードごとの `空き <free>/<max>c・<free>/<max>GB` が表示されること
  - `/status <node>` に空き・1VM 上限（ホスト予約 RAM 控除＋`vm.max_*` 上限反映）が表示されること
  - `/status config` に Flavor ごとの既定値と 1VM 最大値が表示されること
- `tests/mlgate_core/test_vms.py`:
  - `/request`・`/start`・`/change` で上限超過・稼働中空き不足時に最大値／現在空き値がエラーメッセージに含まれること

## 段階 2–5 記録

- 段階 2（テスト実装）: `tests/mlgate_core/test_scheduler.py`・`test_status.py`・`test_render.py`・`test_vms.py` にテストを追加し実装前の失敗を確認。
- 段階 3（機能実装）: `scheduler.py`・`types.py`・`usecases/status.py`・`render.py`・`usecases/vms.py`・`discord/commands.py` を実装し、新規テスト全通過を確認。
- 段階 4（自己レビュー）: 既存の autocomplete ID 値統一規約（`specs/05_discord_spec.md` §1）と衝突しないことを確認。`mlgate_core` の外部 I/O 境界・既存テスト互換性を維持。追加整理点なし。
- 段階 5（ドキュメント同期）: `specs/04_status_spec.md`・`docs/user-guide.md`・`CHANGELOG.md` を更新。
