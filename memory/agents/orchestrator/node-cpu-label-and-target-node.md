# 計画: ノード CPU モデル表示と `/request` 配置先ノード指定

- ブランチ: `feature/2027-01-02/node-cpu-label-and-target-node`
- 日付: 2027-01-02
- フロー: `solo-dev-cycle` + `code-reviewer` + `github-pr`（PR 作成・CI 確認・マージまで）

## 段階 1: 計画

### 背景と合意事項

1. **ノード CPU モデル表示**:
   - 既存ノード名（Proxmox ホスト名・SQLite 主キー・API パス）は変更しない。
   - Proxmox `/nodes/{node}/status` の `cpuinfo.model` を `NodeInventory.cpu_model` に保存する。すでに `active` な既存ノードは 1 分定期処理で疎通確認できたタイミングで 1 回自動補完する。
   - 表示乱れ防止の 2 段構えとして、決定的な自動短縮関数 `format_cpu_model_short()` と `machines.yaml` の任意上書き `nodes.<node>.cpu_label` を用意する（`cpu_label` > 自動短縮 `cpu_model` > `None`）。
   - `#status` / `/status` 一覧とノード詳細セレクトメニューに短縮 CPU 名を表示し、`/status <node>` 詳細にフル CPU 名を表示する。
2. **`/request` の配置先ノード指定**:
   - Discord `/request` に任意の `node` 引数、CLI `mlgatectl request` に任意の `--node` オプションを追加する。省略時は従来どおり Best-Fit 自動選択。
   - 指定ノードが満杯または先行予約でブロック中の場合は、指定ノード限定の `create_queued`（`vms.requested_node`）へ入れる。
   - 事前検証: 存在・`active`・非メンテナンス・`allow_flavors`・GPU/CPU/RAM 収容可否・`node:<name>` スコープの duration / `vm.max_vcpus` / `vm.max_ram_gb` を検査する。
3. **Discord ノード補完**:
   - ノード選択系の autocomplete（`/request` の `node`、`/status` のノード候補、`/maintenance`・`/reboot` の `node`）は `Choice(name="<node> (<cpu_label>)", value="<node>")` を返す（CPU ラベル未設定時は `name == value == <node>`）。
   - `/request` の `node` 補完は入力済み `flavor` があれば収容可能な `active`（非メンテ）ノードに絞り、ノード名・CPU 名のどちらでも検索ヒットさせる。
4. **スコープ外**:
   - GPU 0 枚物理ノード（`nodes.<node>.gpus: {}`）のオンボード・テンプレート構築対応は別タスクに分離する。

### 公開インターフェース変更

- `mlgate_core.machines.NodeDef`: `cpu_label: str | None = None` を追加
- `mlgate_core.types.NodeInventory`: `cpu_model: str | None = None` を追加
- `mlgate_core.types.Node`: `cpu_label: str | None = None` を追加
- `mlgate_core.types.Vm`: `requested_node: str | None = None` を追加
- `mlgate_core.ports.Registry`:
  - `create_vm(..., requested_node: str | None = None)`
  - `update_vm(..., requested_node: str | None | UnsetType = UNSET)`
- `mlgate_core.usecases.vms.request_vm(..., node_name: str | None = None, ...)`
- `mlgate_core.render`:
  - `format_cpu_model_short(raw_model: str) -> str`
  - `resolve_node_cpu_label(node: Node) -> str | None`
  - `format_node_display_label(node: Node) -> str`
- SQLite: `SCHEMA_VERSION = 3`（`vms.requested_node TEXT` を追加、`nodes.spec_json` に `cpu_label` を格納）

### テスト観点

1. `machines.py` / `types.py`: `cpu_label` パースと制約、`NodeInventory.cpu_model` の JSON 往復・型検証
2. `render.py`: CPU 名短縮パターン、優先順位、`#status` / `/status <node>` / セレクトメニュー / 予約返信 / `#activity` / `/status mine` の描画
3. `scheduler.py`: `requested_node` 固定の `create_queued` 引き当てと、指定ノードのみへの飢餓防止ブロック
4. `usecases/vms.py`: `request_vm(..., node_name=...)` の即時配置・指定ノード満杯時の予約・`dispatch_queue` 引き当て・ロールバック時の `requested_node` 維持・各種バリデーションエラー・`change_vm` の指定ノード再検証
5. `usecases/periodic.py`: `cpu_model is None` の既存 `active` ノードの自動補完（1 回のみ、失敗時は他処理を止めない）
6. `sqlite`: v2 → v3 マイグレーション、`requested_node` / `cpu_label` / `cpu_model` の永続化往復
7. `proxmox`: `probe_node_inventory` による `cpuinfo.model` 抽出
8. `discord` / `cli`: `/request` の `node` 引数・autocomplete（CPU ラベル表示・`flavor` 絞り込み・CPU 名検索）、`/status`/`/maintenance`/`/reboot` のノード補完、`mlgatectl request --node`

### リスクと対策

- `dispatch_queue` で `create_queued` の作成に失敗してロールバックする際、`node=None` に戻すが `requested_node` は維持する（指定ノード予約を失わない）。
- 既存テスト（`test_all_slash_command_autocompletes_return_plain_id_values` 等）ではノードに `cpu_model`/`cpu_label` が未設定なので `name == value` のまま通り、CPU 設定済みノードの専用テストで表示ラベル付き補完を検証する。
- `run_periodic_1m` での `cpu_model` 自動補完は、同じ tick で `get_node_storage` に成功した `active` ノードのみ対象とし、電源断ノードへの余計なエラー増加を防ぐ。

## 段階 2〜5 の実施記録

- **段階 2（テスト実装）**: 計画書の 8 観点をすべて先行テストとして追加し、期待どおりの失敗（red）を確認。
- **段階 3（機能実装）**: コア（`machines`, `types`, `ports`, `scheduler`, `render`, `usecases/{nodes,status,vms,periodic}`）およびアダプタ（`sqlite` v3 マイグレーション, `proxmox`, `discord`, `cli`）を実装し `just run` 通過。
- **段階 4（自己レビュー＋`code-reviewer` による独立レビュー）**:
  - 初回レビュー（`request-changes`）の指摘をすべて修正：
    - `scheduler.py`: 構造的に収容不能／不在の `requested_node` 付き `create_queued` がターゲットノードを恒久ブロックしないよう `for cand in candidates` へ統一。
    - `nodes.py` / `render.py`: `retire_node` で `requested_node == node.name` の `create_queued` を `destroyed` として取消・IP 解放・所有者へ取消 DM 送信。
    - `commands.py`: `/change` の `flavor` 補完で `vm_rec.node or vm_rec.requested_node` を参照、ノード補完の検索対象に生 `cpu_model` を追加、`/destroy` 確認画面で `requested_node` を表示。
    - `machines.py` / `vms.py` / `status.py`: `cpu_label` 改行拒否、`_validate_pinned_node_supports_flavor` 抽出、`vm_changed` イベントと `#activity` の `requested_node` 反映、予約サマリの表記を `[node]` へ整理。
    - テスト: `dispatch_queue` 失敗ロールバック実検証、`FakeHypervisor.probe_node_inventory` 呼び出し回数検証＆エラー隔離、v2→v3 単体マイグレーション、専用クラス分離、`node:<name>` duration・非 `active` ノード拒否・`ac_request_node` 上限連動テストを追加。
  - 再レビュー（`request-changes`）で見つかった `retire_node` の DM 重複抑止共有バグ（既存 VM と指定ノード予約の両方を持つユーザーに `node_retiring` 退避案内 DM が届かない）を `notified_uids` と `retire_notice_uids` の分離で修正し、テストでも両方到達を確認。
- **段階 5（ドキュメント同期）**: `specs/{01,02,04,05,12}_*.md`、`docs/{user-guide,discord-readme}.md`、`CHANGELOG.md` を現状実装と同期。
