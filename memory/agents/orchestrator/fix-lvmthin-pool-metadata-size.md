# タスク記録: LVM-thin プール作成時の `--poolmetadatasize` 適正化

## 段階 1: 計画

### 背景と課題

- `provision/node_onboard/storage.py` の `_ensure_lvmthin_hdd_pool` は `lvcreate --type thin-pool -l 100%FREE -n hdd hdd` で LVM-thin プールを作成している。
- 10 TB 級 HDD（例: `pve-3070` の 9.10 TiB）でこのデフォルト作成を行うと、LVM がメタデータ LV を 76 MiB しか確保せず、全体を収めるために **Chunk Size を `8.00m`（8 MiB）まで肥大化** させる。また VG に空きが 0 となり `lvconvert --repair` 用の予備領域も残らない。
- Proxmox VE 公式 (`PVE/API2/Disks/LVMThin.pm`) と同様に、`--poolmetadatasize` を容量の 1%（最小 1 GiB・最大 16 GiB）で確保し、`tmeta`・`pmspare`・`lvconvert --repair` の 3 倍分を差し引いてデータ LV サイズを明示することで、10 TB 級 HDD でも小さいチャンクサイズ（64〜128 KiB 程度）と健全な VG 予備領域を確保する。

### 公開インターフェース

- `provision/node_onboard/storage.py`（および `provision/node_onboard/__init__.py` から再エクスポート）：
  - `LvmThinLayout(data_mib: int, metadata_mib: int)`（frozen dataclass, slots=True）
  - `compute_lvmthin_layout(vg_free_bytes: int) -> LvmThinLayout`
    - 8 GiB 以上の実ディスク：`usable = vg_free - 128 MiB`、`metadata = clamp(usable // 100, 1 GiB, 16 GiB)`（4 MiB 単位に丸め下げ）、`data = usable - 3 * metadata`（4 MiB 単位に丸め下げ）。
    - 8 GiB 未満の小容量テストディスク：`metadata = clamp(vg_free // 100, 4 MiB, 1 GiB)`（4 MiB 単位）、`data = vg_free - 3 * metadata`（4 MiB 単位）。
    - `vg_free_bytes` が小さすぎて有効な薄型プールを組めない場合は `StateError` を送出。
- `_ensure_lvmthin_hdd_pool`：
  - `vgcreate hdd <dev>` の後に `vgs --noheadings --nosuffix --units b -o vg_free hdd` で実空き容量を取得し、`compute_lvmthin_layout` の結果を使って `lvcreate --type thin-pool -L {data_mib}M --poolmetadatasize {metadata_mib}M -n hdd hdd` を実行する。

### テスト観点

- `tests/provision/test_node_onboard.py` の `TestLvmThinLayout`：
  - 9.10 TiB / 20 TiB で `metadata_mib == 16384`（16 GiB 上限）にクランプされること。
  - 500 GiB で約 1% のメタデータサイズになること。
  - 50 GiB で下限 1 GiB（`1024 MiB`）にクランプされること。
  - 4 GiB の小規模ディスクでもエラーにならず有効なレイアウトを返すこと。
  - すべての正常ケースで `data_mib`・`metadata_mib` が 4 MiB 境界であり、かつ `data_mib + 3 * metadata_mib <= vg_free_bytes // (1024 * 1024)` を満たすこと。
  - 0 / 負値 / 極小容量で `StateError` を送出すること。

## 段階 2〜5 の実施記録

- **段階 2（テスト実装）**:
  - `tests/provision/test_node_onboard.py` に `TestLvmThinLayout`（9.10 TiB / 20 TiB / 500 GiB / 50 GiB / 4 GiB のレイアウト検証、4 MiB 境界・`data + 3 * meta <= vg_free` 不変条件、極小容量での `StateError`）を追加し、実装前に Red を確認。
- **段階 3（機能実装）**:
  - `provision/node_onboard/storage.py` に `LvmThinLayout` と `compute_lvmthin_layout` を実装し、`_ensure_lvmthin_hdd_pool` で `vgs --noheadings --nosuffix --units b -o vg_free hdd` から計算した `-L` と `--poolmetadatasize` を `lvcreate` に渡すように変更。
  - `provision/node_onboard/__init__.py` から両シンボルを公開。
  - `TestLvmThinLayout` 9 件すべて Green 確認。
- **段階 4（自己レビュー）**:
  - `git diff` を確認し、実機 Proxmox（`pve-3070`）で `vgs --noheadings --nosuffix --units b -o vg_size,vg_free hdd` が純粋整数を返すことも確認。整理点なし。
- **段階 5（ドキュメント）**:
  - `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。
