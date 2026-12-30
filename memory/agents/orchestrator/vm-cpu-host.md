# vm-cpu-host 開発記録

## 段階 1: 計画

### 背景・原因
- ゲスト VM 上で Claude Code CLI（内部の Bun ランタイムが SSE4.2 必須）をインストール・実行しようとすると `this CPU is missing SSE4.2 support` で失敗した。
- 調査の結果、テンプレート作成（`provision/node_onboard/templates.py` の `qm create`）および VM 作成・起動（`src/mlgate_adapters/proxmox/client.py` の `create_vm` / `start_vm`）のいずれでも Proxmox の CPU タイプを指定しておらず、CLI/API 既定値の `kvm64`（SSE4.2 / AVX / AVX2 非対応）が使われていた。
- 本システムは単体 Proxmox ノード＋GPU パススルー運用であり、物理ノードをまたぐライブマイグレーションは範囲外（`specs/02_user_management_spec.md`）。`cpu: host` にすることでモダン CLI の互換性と ML ワークロードの CPU 命令セット（AVX2 / FMA / AVX-512 等）を両方確保できる。

### 公開インターフェース・契約
- Python 公開シグネチャの変更なし（`HttpxProxmoxHypervisor.create_vm` / `start_vm`、`ensure_templates` / `rebuild_templates`）。
- Proxmox REST API 契約：`create_vm` および `start_vm` が `PUT /nodes/{node}/qemu/{vmid}/config` に `"cpu": "host"` を送信する（これにより既存 VM もテンプレート再構築を待たず次回 `/stop` → `/start` で自動移行される）。
- テンプレート構築契約：`provision/node_onboard/templates.py` の `qm create` に `--cpu host` を付与する。
- スモークテスト・E2E テンプレート：`provision/node_onboard/onboard.py` のスモークテスト `qm set`、および `e2e/provision-cluster.sh` / `e2e/first-boot.sh` の `qm create` にも `--cpu host` を付与する。
- 設計境界：`src/mlgate_core/` は一切変更しない（`architecture-boundaries` 完全維持）。

### 実装ステップ
1. テスト実装（段階 2）：
   - `tests/mlgate_adapters/proxmox/test_proxmox_client.py`：`create_vm` および `start_vm`（GPU あり・なし）が `PUT .../config` に `"cpu": "host"` を送ることを検証する。
   - `tests/provision/test_node_onboard.py`：`ensure_templates` が発行する `qm create` コマンドに `--cpu host` が含まれること、およびオンボードスモークテストの `qm set` に `--cpu host` が含まれることを検証する。
   - 対象テストのみ実行して期待どおりの失敗（red）を確認する。
2. 機能実装（段階 3）：
   - `src/mlgate_adapters/proxmox/client.py` の `create_vm` / `start_vm` に `"cpu": "host"` を追加する。
   - `provision/node_onboard/templates.py` の `qm create` に `--cpu host` を追加する。
   - `provision/node_onboard/onboard.py` のスモークテスト `qm set` に `--cpu host` を追加する。
   - `e2e/provision-cluster.sh` と `e2e/first-boot.sh` の `qm create` に `--cpu host` を追加する。
   - `just run` で全テスト・フォーマット・型チェックの通過を確認する。
3. リファクタリング・自己レビュー（段階 4）：
   - `git diff main...HEAD` を通しで確認し、設計境界・契約・最小 diff を点検する。
4. ドキュメント更新（段階 5）：
   - `specs/03_vm_templates.md` に CPU タイプ `host` を追記。
   - `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。
   - 最終 `just run` を通過させる。

### リスク・注意点
- 稼働中の既存 VM は QEMU プロセス再起動が必要なため、次回 `/stop` → `/start` で反映される。
- `e2e/` は `-enable-kvm -cpu host` 下の nested KVM のため `--cpu host` で整合する。

## 段階 2〜5: テスト・実装・自己レビュー・ドキュメント結果

- 段階 2（テスト実装）: `tests/mlgate_adapters/proxmox/test_proxmox_client.py`（`create_vm`・`start_vm` での `"cpu": "host"` 契約）および `tests/provision/test_node_onboard.py`（`ensure_templates` の `qm create --cpu host` およびスモークテストの `qm set --cpu host`）を追加し、5 件すべてが期待どおりに失敗（red）することを確認。
- 段階 3（機能実装）: `src/mlgate_adapters/proxmox/client.py`、`provision/node_onboard/templates.py`、`provision/node_onboard/onboard.py`、`e2e/provision-cluster.sh`、`e2e/first-boot.sh` に `cpu: host` / `--cpu host` を追加し、`just run`（pre-commit 全項目・pytest 628 passed・pyright 0 errors）通過。
- 段階 4（リファクタリング・自己レビュー）: `git diff main` を通読。全行が要求にトレース可能、`src/mlgate_core/` 無変更（設計境界維持）、`clone_vm` は起動時に必ず `start_vm` を通るため重複設定不要と判断。整理点なし。
- 段階 5（ドキュメント）: `specs/03_vm_templates.md` §3.1 と `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` を更新。
