# タスク記録: `mlgate-guest-init` の QGA タイムアウト修正

## 段階 1: 計画

### 現象と根本原因（実ログ・Prometheus 計測で裏付け済み）

- 2026-12-24 18:31:36 JST、`pve-3070` 上の VM 100 作成（`/request`）で QGA 経由の `/usr/local/sbin/mlgate-guest-init --json-stdin` が `qga_poll_timeout_s = 120.0` 秒を超過してタイムアウトし、ロールバックで VM 100 が破棄された。
- `pve-3070` の `extra_pools` には `fast`（ZFS, 1800 GiB）と `hdd`（LVM-thin, 8500 GiB, `chunksize=8.00m`, `zero=y`）が定義されている。
- Prometheus の実測カウンタ（`node_disk_written_bytes_total`）より、`mlgate-guest-init` 実行中に以下が発生していたことを確認：
  - `dm-4`（VM 100 の `hdd` thin LV）への論理書き込みは約 871 MiB（うち 18:32:15〜18:33:15 は +21.3 MiB）だったが、
  - `sda` / `dm-1`（物理 HDD・`hdd_tdata`）には **17,972 MiB（約 18 GiB）** が 137〜152 MB/s（I/O 使用率 100%）で連続書き込みされた状態で 120 秒タイムアウトを迎えた。
- 8500 GiB sparse イメージでの実測より、`mkfs.ext4 -F -m 1` は論理書き込み 118 MiB（＋ジャーナル初期化）を **4,276 個の 8 MiB チャンク**（`flex_bg` ごとの bitmap / backup superblock 等）に分散配置するため、LVM-thin（`chunk=8MiB, zero=y`）で **34.2 GiB（約 230 秒）** のゼロ埋め書き込みを誘発していた。

### 修正方針と公開インターフェース

1. **`provision/node_onboard/mlgate-guest-init.sh`**：
   - `mount_extra_ext4` 内の `mkfs.ext4` を以下に変更する：
     ```bash
     mkfs.ext4 -F -m 1 -O sparse_super2 \
         -E lazy_itable_init=1,lazy_journal_init=1,nodiscard,packed_meta_blocks=1 \
         "$dev"
     ```
   - 効果（8500 GiB 実測）：触る 8 MiB チャンク数が **4,276 個（34,208 MiB）→ 9 個（72 MiB）**（約 1/475、150 MB/s HDD で約 0.5 秒）に削減され、`e2fsck -fn` も正常通過する。1800 GiB（512 KiB チャンク換算）でも 476.5 MiB → 12.5 MiB に縮小。
   - 公開 CLI 契約（`/usr/local/sbin/mlgate-guest-init --json-stdin` の引数・JSON スキーマ・終了コード）は不変。
2. **`src/mlgate_adapters/proxmox/client.py`**：
   - `HttpxProxmoxHypervisor.configure_guest` のシグネチャは不変。
   - 内部実装として、`_wait_for_qga` の直後・`_qga_exec` の直前に `POST /nodes/{node}/qemu/{vmid}/agent/file-write` で `provision.node_onboard.scripts.load_guest_init_script()` の最新内容を `/usr/local/sbin/mlgate-guest-init`（`encode: 1`）へ同期する。
   - 理由：`pve-3070` 等の既存ノードのテンプレート（`9001` / `9002`）には古いスクリプトが焼き込まれているため、QGA `file-write` による実行前同期を行うことで、30 分かかるテンプレート再ビルドなしに `ml-gate` 更新だけで即座に修正が反映され、今後のスクリプト修正でも既存ノードとの乖離を防げる。
   - 根拠：`PVE/API2/Qemu/Agent.pm` より `file-write` は `encode=1`（既定）で `file-open(mode='wb')` → `file-write` → `file-close` を実行し、既存 `0755` ファイルのパーミッションを保持しつつ最大 60 KiB まで書き込み可能（現在のスクリプトは約 9.3 KiB）。`ml-gate@pam` の `Administrator` ロールは `VM.GuestAgent.FileWrite` 権限を保有。

### テスト観点

1. **Proxmox アダプタ契約テスト（`tests/mlgate_adapters/proxmox/test_proxmox_client.py`）**：
   - `configure_guest` が `agent/ping` の後、`agent/exec` より前に `POST /nodes/{node}/qemu/{vmid}/agent/file-write` を呼び出し、`file="/usr/local/sbin/mlgate-guest-init"`、`encode=1`、`content=load_guest_init_script()` を送信すること。
2. **実バイナリ・境界テスト（`tests/provision/test_node_onboard.py`）**：
   - `load_guest_init_script()` の UTF-8 バイト長が Proxmox QGA `agent/file-write` 上限（60 KiB = 61,440 bytes）未満であること。
   - `mlgate-guest-init.sh` の `mkfs.ext4` 処理（実際のスクリプトから抽出した `format_extra_ext4` 相当、または関数実行）を実バイナリ `mkfs.ext4` で 8500 GiB sparse イメージに対して実行し、書き込まれる 8 MiB チャンク数が十分小さいこと（例: 64 チャンク = 512 MiB 以下）および `e2fsck -fn` が終了コード 0 で通ること。

### リスク・非スコープ

- 既存 `pve-3070` の `hdd` LVM-thin プール（`Chunk=8.00m`）はデータ変更を行わずそのまま運用できる。新規ノード向けの `provision/node_onboard/storage.py` での `--poolmetadatasize` / `--chunksize` 適正化は今回の diff を最小限に保つためスコープ外とし、報告時に改善提案として共有する。
- 本番環境（`192.168.200.2` / `pve-3070`）への変更適用は行わず、PR 作成／適用方法はユーザーに確認する。

## 段階 2〜5 の実施記録

- **段階 2（テスト実装）**:
  - `tests/mlgate_adapters/proxmox/test_proxmox_client.py`: `configure_guest` が `agent/exec` より前に `agent/file-write` で `/usr/local/sbin/mlgate-guest-init`（`encode=1`）へ最新スクリプトを同期することを検証する契約テストを追加（実装前は `StopIteration` で Red 確認）。
  - `tests/provision/test_node_onboard.py`: `load_guest_init_script()` が Proxmox `agent/file-write` の 60 KiB 上限以内であること、および `mlgate-guest-init.sh` の `mount_extra_ext4` を 8500 GiB sparse イメージに対して実バイナリ `mkfs.ext4` / `blkid` / `e2fsck` で実行し、触る 8 MiB チャンク数が 64 以下であることを検証するテストを追加（実装前は 4,276 チャンク＝34,208 MiB で Red 確認）。
- **段階 3（機能実装）**:
  - `provision/node_onboard/mlgate-guest-init.sh`: `mkfs.ext4` に `-O sparse_super2 -E lazy_itable_init=1,lazy_journal_init=1,nodiscard,packed_meta_blocks=1` を適用。
  - `src/mlgate_adapters/proxmox/client.py`: `_qga_write_file` を追加し、`configure_guest` で `_wait_for_qga` 直後に `/usr/local/sbin/mlgate-guest-init` を同期してから `_qga_exec` を実行するように変更。
  - `just run` 全通過（pre-commit / pytest 442 passed / pyright 0 errors）。
- **段階 4（自己レビュー）**:
  - `git diff` を通しで確認。設計境界（`mlgate_core` 非変更・トップレベル import）・カプセル化・エラーパス・テストの実質性すべて問題なし。整理点なし。
- **段階 5（ドキュメント）**:
  - `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。
  - `specs/03_vm_templates.md` §4 に QGA `file-write` 同期の旨を反映。

## 実機検証結果（2026-12-24、`192.168.200.2` → `pve-3070`）

- 本番ツリー（`/home/gop/ml-infra`）を汚さず `/tmp/ml-infra-verify` へ一時展開し、`MemoryNotifier` で Discord 通知を抑止した状態で `request_vm(flavor="3070-1", image="default", duration="1h", name="verify-fix")` → ゲスト内検証 → `destroy_vm` を実行。
- 結果：
  - `request_vm` 全体が **32.0 秒** で完了（`state=running`, `vmid=100`, `ip=192.168.201.1`, `gpus=('gpu-0',)`）。
  - ゲスト内で `id geson`（`uid=20001`, `docker`/`render`/`video` 所属）、`sudo -n id`（`root`）、`/home/geson/fast`（1.8T ext4）・`/home/geson/hdd`（8.3T ext4）の RW、`/home/geson/nas`・`/home/geson/datasets`（15T SMB 3.1.1）のアクセス、`nvidia-smi -L`（NVIDIA GeForce RTX 3070）、`docker --version` をすべて確認。
  - `destroy_vm` で VM 100 およびローカルディスクを正常破棄し、`/tmp/ml-infra-verify` も削除。
