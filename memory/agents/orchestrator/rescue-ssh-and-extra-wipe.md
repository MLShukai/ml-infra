# 計画: 初回導入向け SystemRescue SSH ISO・動的管理者鍵配信・extra volume 安全初期化

作成日: 2026-12-25
ブランチ: `feature/2026-12-25/rescue-ssh-and-extra-wipe`
Worktree: `.agents/worktrees/rescue-ssh-and-extra-wipe`

## 目的

新規物理ノードの初回インストール時に BMC コンソールから手打ちしていた以下の作業を、SSH アクセスおよび自動通知・CLI で安全かつ簡潔に行えるようにする。

1. 案 1: SystemRescue ベースの「調査・初期化用 SSH ISO」と `ml-gate` HTTP 連携（起動時に管理用公開鍵を動的取得して `sshd` を待ち受け、接続コマンド・MAC・`/dev/disk/by-id/...`・既存 FS・GPU PCI/IOMMU を `#ml-admin` へ自動投稿）
2. 案 3:
   - `ml-gate` 管理用公開鍵 + SQLite のアクティブ `ml-admin` ユーザーの登録済み公開鍵 + 任意の追加ファイル（`ssh.admin_authorized_keys_path`）を共通解決し、SystemRescue（`GET /pve-ssh-keys` / `GET /pve-rescue-init`）と Proxmox 無人インストール（`answer.toml` の `root-ssh-keys`）の両方に動的注入する
   - `mlgatectl node wipe-extra <node> <pool> --yes` で、`install_disk` / `rpool` / アクティブマウント / インポート済み ZFS プール / 稼働中 `active` ノード・VM 保有ノードを厳格に保護しつつ、再利用ディスクの `extra_pools`（`fast` / `hdd`）を SSH 経由で安全に初期化する

## 公開インターフェースと設計

### 1. コア型・設定（`src/mlgate_core/types.py`, `src/mlgate_core/ports.py`）

- `CoreConfig`:
  - `extra_admin_ssh_public_keys: tuple[str, ...] = ()` を追加（`SshConfig.admin_authorized_keys_path` から `build_core_config()` が読み込む）
- 新規型（`src/mlgate_core/types.py`）:
  - `PveRescueNic(name: str, mac: str | None = None, ipv4: str | None = None, link_up: bool | None = None)`
  - `PveRescueDisk(devpath: str, by_id_paths: tuple[str, ...] = (), model: str | None = None, size_bytes: int | None = None, fstypes: tuple[str, ...] = (), has_partitions: bool = False)`
  - `PveRescueGpu(pci_address: str, description: str, iommu_group: int | None = None)`
  - `PveRescueReport(ipv4_addresses: tuple[str, ...] = (), nics: tuple[PveRescueNic, ...] = (), dmi_manufacturer: str | None = None, dmi_product: str | None = None, disks: tuple[PveRescueDisk, ...] = (), gpus: tuple[PveRescueGpu, ...] = ())`
  - `WipeExtraPoolResult(node: Node, pool: ExtraPoolName, device: str, resolved_device: str)`
- `NodeProvisioner`（`src/mlgate_core/ports.py`）:
  - `async def wipe_extra_pool(self, node: Node, node_def: NodeDef, pool: ExtraPoolName) -> str: ...`

### 2. コアユースケース・レンダラ（`src/mlgate_core/usecases/`, `src/mlgate_core/render.py`）

- `src/mlgate_core/usecases/pve_install.py`:
  - `collect_admin_ssh_public_keys(registry: Registry, config: CoreConfig | None = None) -> tuple[str, ...]`:
    - `config.onboard_ssh_public_key` + `config.extra_admin_ssh_public_keys` + SQLite 上のアクティブな `is_admin=True` ユーザー（`deleted=False` かつ `delete_at is None`）の全 `ssh_keys` を順序保持・重複除去・改行サニタイズして返す
  - `render_pve_answer_toml(..., extra_ssh_public_keys: Sequence[str] = ())`:
    - `config.onboard_ssh_public_key` と `extra_ssh_public_keys`（および `config.extra_admin_ssh_public_keys`）を重複除去して `root-ssh-keys = [...]` へ出力する
  - `handle_pve_install(...)`:
    - `collect_admin_ssh_public_keys(registry, cfg)` を `render_pve_answer_toml` に渡す
  - `handle_pve_rescue_report(report: PveRescueReport, *, notifier: Notifier, config: CoreConfig | None = None) -> None`:
    - `render_admin_pve_rescue_report(report, env_tag=cfg.env_tag)` を `channel:admin` に送信
- `src/mlgate_core/usecases/nodes.py`:
  - `wipe_node_extra_pool(actor: Actor, node_name: str, pool_name: ExtraPoolName, *, registry: Registry, provisioner: NodeProvisioner, notifier: Notifier, clock: Clock, config: CoreConfig | None = None) -> WipeExtraPoolResult`:
    - 管理者チェック（`require_admin_actor`）
    - ノード存在・`machines.yaml` に該当 `extra_pools[pool_name]` 定義があること
    - `node.state` が `{"pending_install", "installing", "onboarding"}` であること（`active` / `retiring` / `retired` は `StateError` で拒否）
    - ノードに未破棄 VM が 0 台であること（あれば `StateError` で拒否）
    - `provisioner.wipe_extra_pool(node, node_def, pool_name)` を実行し、監査イベント `node_extra_pool_wiped` を記録、`#ml-admin` へ通知
- `src/mlgate_core/render.py`:
  - `render_admin_pve_rescue_report(report: PveRescueReport, *, env_tag: str = "") -> DiscordMessage`
  - `render_admin_extra_pool_wiped(result: WipeExtraPoolResult, *, env_tag: str = "") -> DiscordMessage`

### 3. アダプタ・設定（`src/mlgate_adapters/`）

- `src/mlgate_adapters/config.py`:
  - `SshConfig.admin_authorized_keys_path: Path | None = None`
- `src/mlgate_adapters/runtime.py`:
  - `build_core_config` で `admin_authorized_keys_path` が存在すれば公開鍵行を読み込んで `CoreConfig.extra_admin_ssh_public_keys` に詰める（コメント行 `#`・空行スキップ、ファイル未存在時は空タプル）
- `src/mlgate_adapters/http_install/server.py`:
  - `GET /pve-ssh-keys`: `collect_admin_ssh_public_keys` を `text/plain; charset=utf-8` で返却
  - `GET /pve-rescue-init`: SystemRescue `autorun` 用シェルスクリプト（`GET /pve-ssh-keys` を `/root/.ssh/authorized_keys` へ配置・`sshd` 起動確認・Python で IP/NIC/DMI/ディスク(`/dev/disk/by-id/*`, FS, パーティション)/GPU(PCI+IOMMU) を収集して `POST /pve-rescue-report` へ送信）を `text/x-shellscript; charset=utf-8` で返却
  - `POST /pve-rescue-report`: JSON パースして `handle_pve_rescue_report` を呼び、`200 {"ok": true}` を返却
- `src/mlgate_adapters/cli/app.py`:
  - `mlgatectl node wipe-extra <node> <pool> [--yes]` を追加（`pool` は `fast` / `hdd`、破壊的操作のため `_confirm_destructive` 必須）

### 4. プロビジョニング（`provision/` & `justfile`）

- `provision/node_onboard/storage.py`:
  - `check_wipeable_extra_disk(...)`: `install_disk`・その系統パーティション・`rpool` および全インポート済み ZFS プール・アクティブマウントポイントを厳格に拒否しつつ、未マウントの旧 FS / `blkid` シグネチャ / パーティションは消去対象として許可し canonical パスを返す
  - `wipe_extra_pool_disk(runner: SshRunner, node_def: NodeDef, pool_name: ExtraPoolName) -> str`:
    - `pvesm` に登録済みのプールは拒否
    - `lsblk`・`zpool status -P` で `check_wipeable_extra_disk` を検証
    - 子パーティションと本体の `wipefs -a`・`sgdisk --zap-all`（存在時）・`partprobe`・`udevadm settle` を実行
    - 最後に再検査（`check_safe_extra_disk`）して確実にクリーンになったことを保証して canonical パスを返す
- `provision/node_onboard/onboard.py`:
  - `ProxmoxNodeProvisioner.wipe_extra_pool(...)` を実装
- `provision/rescue_iso/build_rescue_iso.sh`:
  - SystemRescue 公式 ISO に `/sysrescue.d/500-mlgate.yaml`（`nofirewall: true`, `copytoram: true`, `setkmap: "us"`, `autorun.exec.100.url` = `INIT_URL`）を埋め込むスクリプト（`sysrescue-customize` 優先、`xorriso -boot_image any replay` フォールバック）
- `justfile`:
  - `rescue-iso` レシピを追加

## テスト観点

1. **コア単体テスト（`tests/mlgate_core/test_pve_install_and_nodes.py`）**:
   - `collect_admin_ssh_public_keys`: `onboard_ssh_public_key`・`extra_admin_ssh_public_keys`・アクティブ `ml-admin` 鍵の統合と重複除去、一般ユーザー・削除予定/削除済み管理者の除外
   - `handle_pve_install`: 生成される `answer.toml` の `root-ssh-keys` に全管理者鍵が含まれること
   - `handle_pve_rescue_report`: `#ml-admin` へ SSH 接続コマンド・MAC・`/dev/disk/by-id/...`・FS 状態・GPU PCI/IOMMU を含むメッセージが送信されること（`render` 検証含む）
   - `wipe_node_extra_pool`: 権限チェック、未定義プール拒否、`active`/`retiring`/`retired` 拒否、VM 存在時拒否、`onboarding`/`installing`/`pending_install` での正常実行・イベント記録・通知
2. **HTTP アダプタ契約テスト（`tests/mlgate_adapters/http_install/test_http_install_server.py`）**:
   - `GET /pve-ssh-keys` が全管理者鍵を返し、非管理者/削除予定管理者を除外すること（405 含む）
   - `GET /pve-rescue-init` が有効なシェルスクリプト（`bash -n` 通過、正しい URL 埋め込み）を返すこと
   - `POST /pve-rescue-report` の正常系（200 + `#ml-admin` 通知）および異常系（400 / 405）
   - `POST /pve-install` が `answer.toml` の `root-ssh-keys` に SQLite 管理者鍵を反映すること
3. **設定・ランタイムテスト（`tests/mlgate_adapters/test_config.py`）**:
   - `ssh.admin_authorized_keys_path` の読み込み（コメント/空行無視、未存在時空タプル）
4. **CLI 契約テスト（`tests/mlgate_adapters/cli/test_cli.py`）**:
   - `mlgatectl node wipe-extra <node> <pool> --yes` の正常系、`--json` で `--yes` なしの拒否、対話キャンセル
5. **ストレージ安全ガードテスト（`tests/provision/test_node_onboard.py`）**:
   - `check_wipeable_extra_disk`: `install_disk`・親/子系統・`rpool`・他インポート済み ZFS プール・アクティブマウントを拒否し、未マウントの旧 FS/パーティション付きセカンダリディスクは許可すること
   - `wipe_extra_pool_disk`: `pvesm` 登録済み拒否、正常系での `wipefs`/`sgdisk` 呼び出しと後段のクリーン確認

## リスクと対策

- **誤消去リスク**: `wipe_node_extra_pool` は二重三重のガード（コアの `state` & VM=0 制限、CLI の `--yes` / 確認プロンプト、プロビジョナーの `pvesm` 未登録 & `install_disk` / 全インポート済み ZFS / マウント禁止）をかける
- **テスト境界違反**: `mlgate_core` に外部 I/O や `Path` を持ち込まず、`extra_admin_ssh_public_keys` は `build_core_config` が文字列タプルとして注入する
- **既存の `NodeProvisioner` Fake**: `tests/mlgate_core/conftest.py` および `tests/mlgate_adapters/http_install/test_http_install_server.py` の Fake に `wipe_extra_pool` を追加して型整合を維持する

## 段階 3–4 記録（計画外判断・自己レビュー）

- `wipe_node_extra_pool` で `NodeDef` 解決に既存の `_node_def_for_node` を再利用し重複コードを削除
- 自己レビューで `check_safe_extra_disk` と `check_wipeable_extra_disk` の共通 OS/ZFS/マウント保護チェックを `_check_extra_disk_protected` へ抽出して重複を解消
- `render_admin_pve_rescue_report` で DMI・ディスクモデル・GPU 説明文に `_sanitize_guest_text` を適用し Discord マークダウン崩れを防止
- `GET /pve-rescue-init` のテストで bash 構文（`bash -n`）に加えて埋め込み Python heredoc の `compile()` 構文検証も追加
- `mlgatectl node wipe-extra` 実行時にも `provision.node_onboard` の進捗ログを stderr に出力するよう CLI を更新
- 設計境界（`tests/test_layers.py`）および `just run`（pre-commit / pytest / pyright）のすべてで違反なしを確認
