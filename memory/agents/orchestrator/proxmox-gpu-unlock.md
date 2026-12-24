# Proxmox ホスト側での `gpu-unlock` 自動構成（RTX 3000 / 4000 系対応）

日付: 2026-12-24
ブランチ: `feature/2026-12-24/proxmox-gpu-unlock`

## 段階 1: 計画

### 要件

1. 特定の NVIDIA GPU（RTX 3000 系 Ampere および RTX 4000 系 Ada Lovelace）に対して、[Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock) による Tensor Core 速度制限解除を **Proxmox VE ホスト側** でデフォルト有効化する。
2. 対象 GPU の有効化は `machines.yaml` の `gpu_types.<name>.gpu_unlock`（既定 `false`）で宣言的に管理し、`machines.yaml` 内の RTX 3000 / 4000 系（`rtx-3070`, `rtx-4060`, `rtx-4090`）で `gpu_unlock: true` を設定する（RTX 5070 Ti・AMD GPU は無効のまま）。
3. Proxmox ノードの自動受け入れ（`provision/node_onboard/`）の VFIO 構成ステップ内で、対象ノードに搭載された RTX 3000 / 4000 系 GPU の PCI アドレスを `lspci -Dnn` のデバイス ID から自動抽出し、`gpu-unlock` パッケージのビルド・導入、`gpu_unlock.targets=<PCIアドレス一覧>` のカーネル引数反映、`softdep vfio-pci pre: gpu_unlock` による読み込み順序保証、ブートローダー／initramfs 再構築、1 回の再起動、再起動後のモジュール読込検証までを冪等に実行する。
4. `gpu_unlock` 非対象ノード（AMD、RTX 5070 Ti 等）には `gpu-unlock` パッケージを導入せず、以前に設定されていた `gpu_unlock.targets=` や `softdep vfio-pci pre: gpu_unlock` があれば綺麗に除去する。

### 公開インターフェース・契約

1. `src/mlgate_core/machines.py`（純 stdlib 維持）
   - `GpuTypeDef.gpu_unlock: bool = False`
   - `parse_machines_data(raw)`: `gpu_types.<name>.gpu_unlock` を検証（真偽値のみ、`vendor != "nvidia"` かつ `True` は `ValidationError`）。`MachinesConfig.to_dict()` は `gpu_unlock=True` のとき `"gpu_unlock": True` を出力し、`from_json()` で往復できる。
   - `node_wants_gpu_unlock(node: _HasGpus, gpu_types: Mapping[str, GpuTypeDef]) -> bool`: `node.gpus` のうち 1 枚以上の GPU 種別が `gpu_unlock=True` かを判定する純関数。
2. `provision/node_onboard/gpu_unlock.py`（新規モジュール、`provision/node_onboard/__init__.py` から公開）
   - `GPU_UNLOCK_REPO_URL = "https://github.com/Zagitta/gpu-unlock.git"`
   - `GPU_UNLOCK_COMMIT = "7eb51bccae0a0b7e599e084d971170e9a1e82d0c"`（`Zagitta/gpu-unlock` 2.0.0 の検証済みコミット固定）
   - `is_supported_gpu_unlock_device(vendor_id: str, device_id: str) -> bool`: NVIDIA (`10de`) かつ `recipes.c` 記載の Ampere（GA102/GA103/GA104/GA106）および Ada Lovelace（AD102/AD103/AD104/AD106/AD107）PCI デバイス ID に一致するかを判定する（Turing / Blackwell / GA100 / AMD / BMC は `False`）。
   - `select_gpu_unlock_targets(lspci_dnn_output: str, *, pci_devices: tuple[str, ...] = ()) -> tuple[str, ...]`: `lspci -Dnn` からディスプレイクラス（`0300`/`0302`/`0380`）かつ対応 RTX 3000/4000 デバイス ID の PCI アドレスを抽出してソート済みタプルで返す（BMC/ASPEED/Matrox・音声ファンクション `0403` は除外、`pci_devices` 指定時は一致スロット/アドレスに絞り込み）。
   - `ensure_gpu_unlock_installed(runner: SshRunner, *, repo_url: str = GPU_UNLOCK_REPO_URL, commit: str = GPU_UNLOCK_COMMIT) -> bool`:
     - `gpu-unlock-dkms`・`gpu-unlock-firmware` 導入済み かつ `/var/lib/mlgate-gpu-unlock/installed-commit` 一致 かつ `modinfo gpu_unlock` 成功なら `False`（冪等スキップ）。
     - 未導入／旧リビジョンなら Proxmox カーネルヘッダ（`proxmox-headers-$(uname -r)` + `proxmox-default-headers`、フォールバック `pve-headers`）とビルド依存を導入し、`sudo` なしで `make deb` → `apt-get install -y --reinstall` → `modinfo gpu_unlock` 検証 → コミット記録を行い `True` を返す。
3. `provision/node_onboard/vfio.py`
   - `merge_kernel_cmdline(current: str, cpu_vendor: Literal["intel", "amd"], *, gpu_unlock_targets: Sequence[str] = ()) -> tuple[str, bool]`: 既存の `gpu_unlock.targets=...` を除去し、`gpu_unlock_targets` が非空なら `gpu_unlock.targets=<カンマ区切り>` を付与する。
   - `merge_grub_cmdline(grub_text: str, cpu_vendor: Literal["intel", "amd"], *, gpu_unlock_targets: Sequence[str] = ()) -> tuple[str, bool]`: `gpu_unlock_targets` を透過的に反映する。
   - `render_vfio_conf(pci_ids: Sequence[str], *, gpu_unlock: bool = False) -> str`: `gpu_unlock=True` のとき `softdep vfio-pci pre: gpu_unlock` を先頭に追加して `vfio-pci` より先に `gpu_unlock` がロードされる順序を保証する。
   - `configure_vfio(runner: SshRunner, node_def: NodeDef, *, wait_for_recovery: Callable[[], Awaitable[None]], gpu_types: Mapping[str, GpuTypeDef] | None = None) -> bool`:
     - `gpu_types` を参照して `node_wants_gpu_unlock` が真かつ `select_gpu_unlock_targets` が非空のときのみ `ensure_gpu_unlock_installed`・`gpu_unlock.targets=`・`softdep vfio-pci pre: gpu_unlock` を適用する。
     - 構成変更時は 1 回の再起動にまとめ、再起動後（および再実行時）に `test -d /sys/module/gpu_unlock` でモジュール読込を検証する（未ロード時は Secure Boot や initramfs の確認を促す `StateError`）。
4. `provision/node_onboard/onboard.py`
   - `ProxmoxNodeProvisioner.onboard_node` から `configure_vfio(..., gpu_types=gpu_types)` を渡す。
5. `machines.yaml`
   - `rtx-3070`・`rtx-4060`・`rtx-4090` に `gpu_unlock: true` を設定。

### 実装ステップ

1. 段階 1: 計画記録（このファイル）
2. 段階 2: テスト実装（`tests/mlgate_core/test_machines.py`, `tests/provision/test_node_onboard.py`）→ red 確認
3. 段階 3: 機能実装（`src/mlgate_core/machines.py`, `provision/node_onboard/gpu_unlock.py`, `provision/node_onboard/vfio.py`, `provision/node_onboard/onboard.py`, `provision/node_onboard/__init__.py`, `machines.yaml`）→ `just run` green
4. 段階 4: 自己レビュー（`git diff main...HEAD` 精査）とリファクタリング → `just run` green
5. 段階 5: ドキュメント同期（`specs/01_resources.md`, `specs/10_machine_onboarding.md`, `docs/os-install.md`, `CHANGELOG.md`）→ `just run` green
6. コミット・push・PR 作成

### テスト観点

- `mlgate_core.machines`:
  - `gpu_types.<name>.gpu_unlock: true` のパース・既定値 `False`・`to_json()` / `from_json()` 往復
  - 非 bool 値の拒否、AMD GPU への `gpu_unlock: true` 指定の拒否
  - `node_wants_gpu_unlock` が対象 GPU 搭載ノードで `True`、非対象（RTX 5070 Ti / AMD）で `False` を返すこと
  - リポジトリの実際の `machines.yaml` がパースでき、`rtx-3070` / `rtx-4060` / `rtx-4090` が `gpu_unlock=True`、`rtx-5070ti` / AMD が `False` であること
- `provision.node_onboard.gpu_unlock`:
  - `is_supported_gpu_unlock_device`: RTX 3000（3060/3070/3080/3090 等）および RTX 4000（4060/4070/4080/4090 等）が `True`、RTX 2000（Turing）・RTX 5000（Blackwell）・GA100・AMD・ASPEED が `False`
  - `select_gpu_unlock_targets`: `lspci -Dnn` 出力から複数 RTX 3000/4000 のディスプレイ機能のみ抽出し音声機能 `0403`・BMC・Turing・Blackwell・AMD を除外、`pci_devices` 絞り込みも機能すること
  - `ensure_gpu_unlock_installed`: 初回はビルド依存・Proxmox カーネルヘッダ・git clone/checkout・`make deb`（`sudo` なし）・`.deb` 導入・`modinfo` 確認・スタンプ保存まで実行し `True`、2 回目はスキップして `False` を返すこと
- `provision.node_onboard.vfio` & `onboard`:
  - `merge_kernel_cmdline` / `merge_grub_cmdline` での `gpu_unlock.targets=...` 付与・更新・除去と冪等性
  - `render_vfio_conf(..., gpu_unlock=True/False)` の `softdep vfio-pci pre: gpu_unlock` 有無
  - `configure_vfio`:
    - RTX 3000/4000 搭載ノードで `gpu_unlock` 導入＋`gpu_unlock.targets=...`＋`softdep` 設定＋1 回再起動＋`/sys/module/gpu_unlock` 検証、2 回目は再起動なし冪等
    - RTX 5070 Ti / AMD ノードでは `gpu-unlock` 未導入かつ既存の `gpu_unlock.targets=` が除去されること
    - 再起動後に `/sys/module/gpu_unlock` が不在なら `StateError` で検知すること
  - `ProxmoxNodeProvisioner.onboard_node`: `gpu_types` が `configure_vfio` に渡され、RTX 4090 / 3070 ノード受け入れで一気通貫動作し 2 回目も冪等であること

### リスク・判断メモ

- `Zagitta/gpu-unlock` の `Makefile` の `install-deb` は `sudo` を呼ぶため、最小構成の Proxmox VE（`root` 実行・`sudo` 未導入）では失敗する。そのため `ensure_gpu_unlock_installed` ではビルド依存・Proxmox ヘッダを直接 `apt-get` で入れ、`make deb` → `apt-get install -y --reinstall` を `sudo` なしで実行する。
- `Zagitta/gpu-unlock` は `main` が流動的なため、テスト済み `2.0.0` のコミット SHA（`7eb51bccae0a0b7e599e084d971170e9a1e82d0c`）に固定し、バージョン更新時は定数 1 箇所の変更で全ノードの再受け入れ時に自動更新される設計にする。
- `machines.yaml` にはノード単位の上書きフィールド（`nodes.<name>.gpu_unlock`）は現時点で追加しない（要求範囲外であり `GpuTypeDef.gpu_unlock` のみで要件を完全に満たし、`Node` / SQLite スキーマ変更も不要になるため）。

## 段階 4: 自己レビューとリファクタリング

`git diff main` および新規ファイル `provision/node_onboard/gpu_unlock.py` を通しで精査した。

- **境界チェック**: `src/mlgate_core/machines.py` は純 stdlib のまま（外部 I/O 混入なし）。`tests/test_layers.py` 通過。
- **秘密情報・本番隔離**: テストは `192.168.250.*` のみ使用、秘密情報・本番 IP なし。
- **カプセル化**: 内部定数・ヘルパー（`_RTX_3000_DEVICE_IDS`, `_RTX_4000_DEVICE_IDS`, `_is_installed_at_commit`, `_verify_gpu_unlock_loaded` 等）はすべて `_` prefix。
- **発見と修正**:
  1. 既存のローカルクローン `/var/lib/mlgate-gpu-unlock/src` が残っている状態で `repo_url` が変更された場合に古い `origin` を参照し続けないよう、`fetch` 前に `git remote set-url origin` を追加。
  2. コミット更新時（`commit` 引数変更時）に再ビルドとスタンプ更新が走ることをテストに追加して回帰防止を強化。
  3. ZFS/UEFI 環境で `update-initramfs -u -k all` の後に `proxmox-boot-tool refresh` が走る順序になっていることを確認し、ESP への initramfs 同期漏れを防止。
  4. `Zagitta/gpu-unlock` の `extract_gsp.py` / `extract_boot_assets.py` の実依存（標準ライブラリ + `zstd`）を照合し、ビルド依存パッケージ漏れがないことを確認。

## 段階 5: ドキュメント同期

- `specs/01_resources.md`: `gpu_types.<type>.gpu_unlock: true` の仕様と `machines.yaml` 例を反映
- `specs/10_machine_onboarding.md`: BIOS 前提（Secure Boot Disabled）およびオンボード手順 3（IOMMU・VFIO・`gpu-unlock` 構成）を更新
- `docs/os-install.md`: BIOS/UEFI 手順と自動受け入れ説明を同期
- `CHANGELOG.md`: `## [Unreleased]` に Proxmox ホスト側 `gpu-unlock` 自動構成を追記
