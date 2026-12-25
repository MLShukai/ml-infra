# タスク記録: `desktop_display_pci` によるディスプレイ用 GPU 指定（iGPU / 複数 GPU 対応）

## 段階 1: 計画

### 要件

1. **5070 Ti 機（Ryzen 7 8700G / Radeon 780M iGPU）**
   - `image: default` では RTX 5070 Ti のみパススルーし、iGPU は渡さない
   - `image: desktop` では RTX 5070 Ti ＋ 8700G iGPU をパススルーし、`nvidia-drm modeset=0` ＋ `mutter-device-ignore` ＋ Mesa 既定化により 5070 Ti は計算（CUDA）専用に維持し、デスクトップ描画・仮想ディスプレイ・Sunshine エンコード（VAAPI）はすべて 8700G iGPU に任せる
   - Ryzen 8700G の AMD iGPU リセットバグ対策として、ホスト側で `d3cold_allowed=0` udev ルールを配置し、ゲスト側でシャットダウン時に `amdgpu` をクリーンに `unbind` する systemd ユニットを組み込む
2. **4060 x2 機（PCIe x8 側 + PCIe x4 側）**
   - 2 枚とも計算用 GPU（`gpus: { rtx-4060: 2 }`、`allow_flavors: [4060-2]`）としてパススルーしつつ、`desktop` イメージ時は PCIe x4 側をディスプレイ用 GPU に固定する
   - `hostpci` の順序を常に「計算優先 GPU を先頭、`desktop_display_pci` を末尾」に揃えることで、`default` / `desktop` ともに `cuda:0` が高速な x8 側になり、`desktop` 時は x4 側がプライマリ出力、x8 側が `mutter-device-ignore` になる

### 公開インターフェース・データモデル変更

1. **`src/mlgate_core/machines.py`**
   - `normalize_pci_address(raw: str, *, field_name: str = "pci") -> str` を公開（`BB:DD.F` → `0000:bb:dd.f`、`DDDD:BB:DD.F` の小文字化と検証）
   - `NodeDef.desktop_display_pci: str | None = None` を追加
   - `parse_machines_data` で `nodes.<name>.desktop_display_pci` を任意パース・正規化、`MachinesConfig.to_dict()` / `from_json()` で往復保持
2. **`src/mlgate_core/types.py`**
   - `Node.desktop_display_pci: str | None = None` を追加
   - `NodeInventory.desktop_display_gpu: NodeGpuInfo | None = None` を追加（`to_dict()` / `from_dict()` で既存 JSON と後方互換）
3. **`src/mlgate_core/scheduler.py`**
   - `VmPassthroughPlan(gpus: tuple[NodeGpuInfo, ...], display_gpu_index: int | None = None)` を追加
   - `plan_vm_passthrough_gpus(node: Node, assigned_gpus: Sequence[NodeGpuInfo], image: VmImage) -> VmPassthroughPlan` を追加
     - `desktop_display_pci` 未設定: そのまま返し `display_gpu_index = None`
     - `desktop_display_pci` が `assigned_gpus` 内に含まれる（例: 4060 x2 の x4 側）: 非ディスプレイ GPU を先頭・ディスプレイ GPU を末尾に並べ替え、`image == "desktop"` なら `display_gpu_index = len(gpus) - 1`、`default` なら `None`
     - `desktop_display_pci` が `assigned_gpus` 外の補助 GPU（`node.inventory.desktop_display_gpu`、例: 8700G iGPU）: `image == "default"` なら `assigned_gpus` のみで `display_gpu_index = None`、`image == "desktop"` なら末尾に補助 GPU を追加し `display_gpu_index = len(gpus) - 1`
   - `select_gpu_slice(..., image: VmImage = "default")`・`select_best_fit_node(..., image: VmImage = "default")` に `image` を追加し、補助 iGPU を持つノードで既に `running` の `desktop` VM がある場合は 2 台目の `desktop` VM を排他する（`default` VM は影響なし）。`_evaluate_queue` でも `image=vm.image` を伝播
4. **`src/mlgate_core/ports.py`**
   - `Hypervisor.setup_desktop(self, node: Node, *, vmid: int, username: str, display_gpu_index: int | None = None) -> DesktopCredentials`
   - `Hypervisor.probe_node_inventory(self, node: Node, *, pci_devices: tuple[str, ...] = (), desktop_display_pci: str | None = None) -> NodeInventory`
5. **`src/mlgate_core/usecases/nodes.py` & `src/mlgate_adapters/sqlite/registry.py`**
   - `Node.desktop_display_pci` を `sync_machines_from_yaml` / `_node_spec_changed` / `_node_def_for_node` / `SqliteRegistry` の `spec_json` で往復保持（既存 DB の `spec_json` にキーがなければ `None`）
6. **`src/mlgate_core/usecases/vms.py`**
   - `request_vm` / `start_vm` / `dispatch_queue` で `plan_vm_passthrough_gpus` を使い、`create_vm` / `start_vm` に並び替え・補助 GPU 追加済みの `plan.gpus` を渡し、`setup_desktop` に `display_gpu_index=plan.display_gpu_index` を渡す（`vm.assigned_gpus` には計算用 GPU のみ保存）
   - `desktop_control` でも稼働中 VM の `display_gpu_index` を計算して `setup_desktop` へ渡す
   - `request_vm` / `start_vm` で `select_best_fit_node` / `select_gpu_slice` へ `image` を渡す
7. **`src/mlgate_adapters/proxmox/client.py`**
   - `setup_desktop`: `display_gpu_index` を JSON stdin に含めて `mlgate-desktop-init` へ渡す
   - `probe_node_inventory`: `desktop_display_pci` を受け取り（未指定時は `node.desktop_display_pci` を参照）、計算用 GPU との重複／補助 GPU 分離を行い `NodeInventory.desktop_display_gpu` を設定。IOMMU グループ分離検証の対象にも含める
8. **`provision/node_onboard/`**
   - `vfio.py`:
     - `select_vfio_pci_ids(..., desktop_display_pci: str | None = None)` で `desktop_display_pci` のスロットも必ず VFIO 対象に含める
     - `render_blacklist_conf(*, include_intel: bool = False)` で Intel iGPU 指定時のみ `i915` / `xe` を追加
     - `render_igpu_d3cold_udev_rule(pci_address: str) -> str` を追加し、`configure_vfio` で AMD 補助 iGPU 向けに `/etc/udev/rules.d/99-mlgate-igpu-d3cold.rules` を配置＋即時反映
   - `onboard.py`:
     - `probe_node_inventory(..., desktop_display_pci=node_def.desktop_display_pci)` を呼び出す
     - `validate_node_inventory` で `node_def.desktop_display_pci` 指定時に `inventory.desktop_display_gpu` の存在と `iommu_group >= 0` を検証
   - `scripts.py` & `templates.py`:
     - `render_amdgpu_unbind_service()` を追加し、`desktop` テンプレートに `firmware-amd-graphics`・`mesa-va-drivers`・`mesa-vulkan-drivers` と `mlgate-amdgpu-unbind.service` を組み込む
   - `mlgate-virtual-display.sh`:
     - `/etc/mlgate/display-gpu.json`（環境変数 `MLGATE_DISPLAY_GPU_CONFIG`）に `pci_address` が指定されている場合、その PCI アドレスの DRM カードのみを対象に仮想モニター（EDID）を有効化する
   - `mlgate-desktop-init.sh`:
     - JSON stdin の任意フィールド `display_gpu_index` を受け取り、`/sys/bus/pci/devices/` の GPU（PCI class `0x03*`、vendor `0x10de`/`0x1002`/`0x8086`）の BDF 昇順から対象 PCI アドレス・非対象 PCI アドレス・対象ベンダーを解決する
     - `/etc/mlgate/display-gpu.json` と `/etc/udev/rules.d/61-mlgate-mutter-gpu.rules`（対象に `mutter-device-preferred-primary`、非対象に `mutter-device-ignore`）を更新
     - 対象ベンダーが非 NVIDIA のとき：`/etc/modprobe.d/mlgate-drm.conf` に `options nvidia-drm modeset=0` を書き、ユーザー環境ファイル（`~/.config/environment.d/60-mlgate-display-gpu.conf`）で Mesa GLX/EGL を既定化し、`sunshine.conf` に `encoder = vaapi` と対象 render ノードの `adapter_name` を設定する
     - 対象ベンダーが NVIDIA（または `display_gpu_index` 未指定）のとき：`options nvidia-drm modeset=1` を設定し、Mesa 固定環境ファイルを削除する

### テスト観点

1. `tests/mlgate_core/test_machines.py`
   - `desktop_display_pci` の正常パース（短縮 `c6:00.0` → `0000:c6:00.0`）・JSON 往復・不正形式拒否
2. `tests/mlgate_core/test_scheduler.py`
   - `plan_vm_passthrough_gpus`: 未設定 / 補助 iGPU（`default` は付与せず、`desktop` は末尾追加 & `index=1`）/ 4060 x2 計算 GPU 内（`default`/`desktop` ともに x4 側を末尾配置、`desktop` のみ `index=1`）
   - 補助 iGPU を持つマルチ GPU ノードでの `desktop` VM 同時起動排他（`default` VM は同居可、2 台目の `desktop` VM は他ノードまたはキュー待ち）
3. `tests/mlgate_core/test_vms.py`
   - 5070 Ti + 8700G iGPU ノードで `request_vm(..., image="default")` は 5070 Ti のみ渡し、`request_vm(..., image="desktop")` は `[5070ti, igpu]` と `display_gpu_index=1` を渡す（`vm.assigned_gpus` は計算用のみ）
   - 4060 x2 ノードで `desktop` 起動・`/shutdown`・`/start`・`/desktop`・キュー引き当てすべてで x4 側が末尾配置＆ `display_gpu_index=1` になる
4. `tests/mlgate_adapters/sqlite/test_registry.py`
   - `Node.desktop_display_pci` と `NodeInventory.desktop_display_gpu` の SQLite 永続化往復と既存レコード互換
5. `tests/mlgate_adapters/proxmox/test_proxmox_client.py`
   - `probe_node_inventory`: 5070 Ti + 8700G AMD iGPU の分離検出・4060 x2 の x4 側検出・IOMMU グループ汚染検出
   - `setup_desktop`: `display_gpu_index` が JSON stdin に正しく渡る契約検証
6. `tests/provision/test_node_onboard.py`
   - `select_vfio_pci_ids`（`desktop_display_pci` 含む、Intel/AMD iGPU）・`render_blacklist_conf(include_intel=...)`・`render_igpu_d3cold_udev_rule`
   - `validate_node_inventory`（`desktop_display_pci` 未検出エラー）
   - `mlgate-virtual-display.sh` 実実行テスト：複数 DRM カード時に `/etc/mlgate/display-gpu.json` の指定 PCI アドレス側だけ仮想モニターを有効化する（別カードが `boot_vga=1` でも指定カードを優先）
   - `mlgate-desktop-init.sh` の GPU 解決・`sunshine.conf`・udev ルール・modprobe 設定の実実行テスト（5070 Ti + 8700G iGPU ケースおよび 4060 x2 ケース）
   - `templates.py` の `desktop` カスタマイズスクリプトの構文チェック＆ AMD iGPU パッケージ・`mlgate-amdgpu-unbind.service` の組み込み検証

### リスクと軽減策

- **リスク**: `nvidia-drm modeset=0` 時に `/sys/class/drm` から NVIDIA カードが消えてインデックスがずれる
  - **対策**: ゲスト側の `display_gpu_index` 解決は `/sys/class/drm` ではなく `/sys/bus/pci/devices/`（PCI class `0x03*`）を BDF 昇順で列挙して行い、解決後の PCI アドレスで DRM / udev / render ノードを特定する
- **リスク**: `desktop` テンプレートのサイズ・QGA 60 KiB 上限
  - **対策**: 既存の `test_guest_init_script_fits_proxmox_qga_file_write_limit` で全スクリプトの base64 60 KiB 以内を検証する
- **リスク**: Ryzen 8700G 実機で VBIOS ROM（`romfile=`）が必要になる可能性
  - **対策**: 本タスクでは `d3cold_allowed=0` と `amdgpu` シャットダウン unbind までを組み込み、`romfile` は実機検証で要否を確認してから最小限で追加する

## 段階 2〜3: テスト実装・機能実装

- テストを先行追加し（red 確認）、`src/mlgate_core/`・`src/mlgate_adapters/`・`provision/node_onboard/` を実装して `just run` を green 化。
- `codespell` の DRM render ノード接頭辞に対する誤検知を文字列連結で回避し、`mlgate-desktop-init.sh` の JSON stdin 引数（`${DISPLAY_IDX_FILE:-}`）で既存テストとの互換性を保持。

## 段階 4: リファクタリング・`code-reviewer` レビュー対応

`code-reviewer` による独立レビュー（`memory/agents/code-reviewer/desktop-display-pci.md`）で must-fix 6 件・should-fix 6 件・nit 4 件を受領し、以下を対応した。

- **must-fix #1（APU 同スロット保護）**: `vfio.py` (`select_vfio_pci_ids`) と `proxmox/client.py` (`probe_node_inventory`) で、同一スロットでも同ベンダーかつ display (`03xx`) / audio (`0403`) クラスのみを許可し、Ryzen 8700G 同一スロット上の `1022:*` USB xHCI / PSP / ACP 等を誤バインド・IOMMU 見落とししないよう修正。
- **must-fix #2（systemd 停止順序・初回 active 化）**: `mlgate-amdgpu-unbind.service` を `Before=display-manager.service gdm.service gdm3.service systemd-user-sessions.service` に変更し、`mlgate-desktop-init.sh` で差分更新＋`systemctl enable --now` を実行するよう修正。
- **must-fix #3 & should-fix #1（早期ブート待機と残留強制出力リセット）**: `mlgate-virtual-display.sh` の待機ループを `target_pci` 対応にし、非対象カードの古い強制接続状態を `detect` へ戻すようにした。
- **must-fix #4（dGPU 欠損時の iGPU 誤認防止）**: `probe_node_inventory` に `gpu_types` を渡し、期待ベンダーで計算用 GPU を絞るよう修正。
- **must-fix #5（補助 iGPU と計算用 GPU の IOMMU 重複検証）**: `probe_node_inventory`・`validate_node_inventory` の双方で重複グループを拒否。
- **must-fix #6 & nit #3（`desktop_display_pci` 削除時の即時反映）**: `scheduler.py` で `node.desktop_display_pci` のみを正本とし、`_norm_pci` を `normalize_pci_address` へ統一。
- **should-fix #2〜#6 & nit #1〜#2**: `sunshine.conf` の VAAPI→NVIDIA クリーンアップ＆原子的書き換え、`systemctl --user set-environment / unset-environment` 反映、`nvidia_drm` reload 失敗ログ、`vfio.py` の `shlex.quote` ＆ Intel `softdep`、`desktop_control` の `assigned_infos` 欠損ガード、Python 出力の番兵付き 1 回 `read` 化、テスト本番 IP 除去・テスト拡充を実施。
- **nit #4（却下・意図維持）**: マルチ GPU + 補助 iGPU ノードで 2 台目 `desktop` VM がキュー待ちのとき `(node.name, gpu_type)` でブロックする挙動は、厳密 FIFO・飢餓防止の一貫性のため現行仕様を維持。
- 再レビューにて `code-reviewer` から **verdict: approve** を取得。

## 段階 5: ドキュメント同期

- `machines.yaml`（コメント例）・`specs/01_resources.md`・`specs/03_vm_templates.md`・`specs/10_machine_onboarding.md`・`specs/11_remote_desktop.md`・`CHANGELOG.md` を現状コードに合わせて更新。
