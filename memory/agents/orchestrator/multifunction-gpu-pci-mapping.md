# multifunction-gpu-pci-mapping 開発記録

## 段階 1: 計画

### 背景・実機検証で判明した原因
- `pve-5070ti`（RTX 5070 Ti / GB203, `nvidia-open 620.70.10`）で、コールドブート直後の初回 VM 起動でも `nvidia-smi` が `No devices were found` になった。
- ゲスト `dmesg` で `kgspSendInitRpcs_IMPL: GMCAPI_CMD_GSP_INIT failed: 0x65`（GSP RPC タイムアウト）→ 直後のリトライで `unexpected WPR2 already up` を確認。
- 変数分離による実機検証の結果：
  - `cpu: host` 単独: NG（再現）
  - `rombar=0` + 単一ファンクション `.0` のみ: NG（再現）
  - **マルチファンクション `path=0000:01:00`（`.0` VGA + `.1` Audio をまとめて渡す、デフォルト `rombar=1`・デフォルト CPU）**: OK（`NVIDIA GeForce RTX 5070 Ti, 620.70.10` が即座に認識し、SBR なしの通常 `qm shutdown` → `qm start` 反復でも安定動作）
- Proxmox VE の `PVE::Mapping::PCI` 仕様では、`path` から `.0` を省略（例: `path=0000:01:00`）するとスロット全体（全ファンクション）がマッピングされ、`id` / `subsystem-id` / `iommugroup` は先頭デバイスの属性が使われる。
- 一方、Ryzen 7 8700G の APU（`0000:71:00.0`）は同一スロットにホスト用 PSP（`71:00.2`）・USB（`71:00.3/.4`、別ベンダー `0x1022`・別 IOMMU グループ）および別 IOMMU グループの Audio（`71:00.1`）が存在するため、単一ファンクション `path=0000:71:00.0` を維持する必要がある。

### 公開インターフェース
- 変更なし（`HttpxProxmoxHypervisor.create_vm` / `start_vm` のシグネチャ・`mlgate-gpu-<pci>` マッピング ID 形式はそのまま）。

### 実装ステップ
1. `src/mlgate_adapters/proxmox/client.py` に `_resolve_pci_mapping_path(norm_addr, pci_entry, pci_by_addr)` を追加：
   - `norm_addr` が `.0` で終わり、同一スロットに 1 つ以上の兄弟ファンクションが存在し、**全兄弟**が同一ベンダー・同一 IOMMU グループ・GPU 付随クラス（`0x03`, `0x0403`, `0x0c03`, `0x0c80`）である場合のみ、スロットアドレス（`.0` なし、例: `0000:01:00`）を返す。
   - それ以外（単一ファンクション、APU の別 IOMMU グループ/異ベンダー/非 GPU 兄弟を含む場合）は `norm_addr`（例: `0000:71:00.0`）をそのまま返す。
2. `_ensure_pci_mappings()` が `_build_pci_map_entry(..., map_path=resolved_path)` を使うように変更する。既存マッピングが `path=0000:01:00.0` の場合、`existing_maps != [expected_fields]` により次回の VM 作成/起動時に自動で `PUT /cluster/mapping/pci/<id>` へ更新される。
3. `tests/mlgate_adapters/proxmox/test_proxmox_client.py` に契約テストを追加。

### 設計境界・リスク確認
- `src/mlgate_core/` は無変更（`architecture-boundaries` 完全維持）。
- APU 同一スロットのホスト PSP/USB を誤って VM に渡さないことをテストで固定する。

## 段階 2〜5: 実装・自己レビュー・ドキュメント結果

- 段階 2（テスト実装）: `tests/mlgate_adapters/proxmox/test_proxmox_client.py` にマルチファンクション離散 GPU（旧単一ファンクションマッピングの自動更新含む）および APU / 非 GPU 兄弟ファンクション保護の契約テストを追加し、実装前の red を確認。
- 段階 3（機能実装）: `src/mlgate_adapters/proxmox/client.py` に `_GPU_COMPANION_CLASS_PREFIXES` と `_resolve_pci_mapping_path()` を追加し、`_ensure_pci_mappings()` で使用。`just run`（504 passed, pyright 0 errors）通過。
- 段階 4（自己レビュー・リファクタリング）: `git diff main -- src/` を確認。`codespell` 指摘（`HDA` → `HD Audio`）修正済み、設計境界・カプセル化・エッジケース（`bool` 除外、APU 異ベンダー・異 IOMMU グループ保護）問題なし。
- 段階 5（ドキュメント）: `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` を更新。
