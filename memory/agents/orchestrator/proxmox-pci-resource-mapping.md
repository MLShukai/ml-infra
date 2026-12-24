# Proxmox PCI Resource Mapping 対応（`only root can set 'hostpci0' config for non-mapped devices` 修正）

## 1. 計画

### 原因
- Proxmox VE 8+（PVE 9 を含む）では、`PVE::API2::Qemu::check_hostpci_perm` が非マップド（`host=<pci_addr>`）の `hostpci*` 設定をパスワード認証の `root@pam` のみにハードコード制限している。
- `HttpxProxmoxHypervisor`（`src/mlgate_adapters/proxmox/client.py`）は API トークン（`ml-gate@pam!ml-gate`、`Administrator` ロール、`--privsep 0`）で `PUT /nodes/{node}/qemu/{vmid}/config` に `hostpci0: "<pci_address>,pcie=1"` を送信しているため、`500 only root can set 'hostpci0' config for non-mapped devices` で失敗する。

### 方針
- `mlgate_core`（`Hypervisor` Protocol / `NodeGpuInfo` / `usecases/vms.py`）の公開インターフェースは変更せず、`src/mlgate_adapters/proxmox/client.py` 内で完結させる。
- `HttpxProxmoxHypervisor` の `create_vm` / `start_vm` で `assigned_gpus` がある場合、VM 設定更新前に Proxmox PCI Resource Mapping（`/cluster/mapping/pci`）を冪等に作成・更新し、`hostpci{idx}` には `mapping=<id>,pcie=1` を指定する。
  - マッピング ID: `mlgate-gpu-<normalized-pci-addr-with-hyphens>`（例: `mlgate-gpu-0000-01-00-0`、`pve-configid` 準拠）。
  - `GET /nodes/{node}/hardware/pci` から `vendor` / `device` / `iommugroup` / `subsystem_vendor` / `subsystem_device` を取得し、`map` プロパティ文字列 `node=<node>,path=<pci>,id=<vendor>:<device>[,iommugroup=<grp>][,subsystem-id=<subv>:<subd>]` を組み立てる。
  - `GET /cluster/mapping/pci` と突き合わせ、既存の単一 `map` エントリがキー順序非依存で一致していれば書き込みゼロ（冪等）。未存在なら `POST /cluster/mapping/pci`、内容ドリフト時は `PUT /cluster/mapping/pci/{id}` で更新する。
- これにより、オンボード済みの既存ノード（`pve-3070` 等）を再オンボードせずに即座に修復できる。
- E2E 用 `pve-e2e-api-shim.py`（`e2e/provision-cluster.sh`）でも `/api2/json/cluster/mapping/pci`（`GET`/`POST`/`PUT`）を仮想化して、E2E テストとの整合性を維持する。

### テスト観点
1. `create_vm`：マッピング未存在時に `POST /cluster/mapping/pci` を発行し、`hostpci0: "mapping=mlgate-gpu-0000-01-00-0,pcie=1"` を設定すること（`subsystem-id` あり・なし両方）。
2. `create_vm`：キー順が異なる同一内容のマッピングが既存の場合は `POST`/`PUT` を発行せずそのままアタッチすること（冪等性）。
3. `create_vm`：既存マッピングの内容が異なる場合（`iommugroup` や `id` の変化）は `PUT /cluster/mapping/pci/{id}` で更新すること。
4. `create_vm`：対象 PCI アドレスが `/hardware/pci` に存在しない、または `vendor`/`device` が欠落している場合に `ExternalServiceError` を送出すること。
5. `start_vm`：マッピング確保後に `hostpci0: "mapping=...,pcie=1"` と `delete: "hostpci1"` を送ること。`assigned_gpus` が空なら `/cluster/mapping/pci` を呼ばないこと。
6. `shutdown_vm`：`mapping=...` 形式の `hostpci*` を `delete` で取り外せること。

## 4. 自己レビュー・リファクタリング結果

- **発見・対応**: `create_vm` で `_ensure_pci_mappings` を `clone` / `resize` の後ではなく先頭に移動した。これにより PCI デバイス欠落やマッピング作成エラー時に無駄な VM クローンやディスク確保を起こさず fail-fast できる。
- **設計境界・規約確認**:
  - `src/mlgate_core/` の変更なし（公開 IF・層分離を維持）。
  - 追加したヘルパーはすべて `_` prefix でカプセル化済み。
  - テストは `HttpxProxmoxHypervisor` の公開メソッドと HTTP 契約のみを検証。
  - `e2e/provision-cluster.sh` の `pve-e2e-api-shim.py` にも `/cluster/mapping/pci` を対応させ整合性を維持。
