# アンダーバーを含むユーザー名の VM 名正規化対応

- ブランチ: `fix/2026-12-27/vm-name-underscore-user`
- Worktree: `.agents/worktrees/vm-name-underscore-user`

## 段階 1: 計画

### 背景・原因

- `validate_username`（`USERNAME_RE = ^[a-z][a-z0-9_-]{1,20}$`）は Linux / SMB ユーザー名として `_` を許可している（例: `singup_009`）。
- 一方、VM 名（`VM_NAME_RE = ^[a-z][a-z0-9-]{2,40}$`）は Proxmox VE の `dns-name`（RFC 1123）制約に従い `_` を禁止している。
- `normalize_vm_name` が `prefix = f"{username}-"` をそのまま使っていたため、`_` を含むユーザーは `/request`・`/clone`・`/rename` のすべて（`name` 省略時の自動連番を含む）で `ValidationError` となっていた。
- 全コード調査の結果、`ml-smb`・Proxmox `ciuser`・`mlgate-guest-init.sh`・`mlgate-desktop-init.sh` はすべて `[a-z][a-z0-9_-]{1,20}` に対応済みであり、`vm.name` から `username` を逆引きする箇所も存在しない（所有権は `vm.user_id` で管理）。

### 公開インターフェース・仕様

- `normalize_vm_name(username: str, raw_name: str | None, existing_names: AbstractSet[str]) -> str` のシグネチャは変更しない。
- VM 名プレフィックスでは `username` 内の `_` を `-` に正規化する（`prefix = f"{username.replace('_', '-')}-"`）。
- `raw_name` の扱い:
  - 省略 / 空白のみ: `f"{prefix}{idx}"` で `existing_names` に無い最小連番を採番する（例: `singup_009` → `singup-009-1`）。
  - 既に `prefix`（`singup-009-`）または生ユーザー名プレフィックス `f"{username}-"`（`singup_009-`）で始まる場合: プレフィックスの重複を避けつつスラッグ部を `VM_SLUG_RE` で検証し、`f"{prefix}{slug}"` を返す。
  - プレフィックスなしの場合: `raw_name.strip()` を `VM_SLUG_RE` で検証し、`f"{prefix}{slug}"` を返す（例: `singup-001` → `singup-009-singup-001`）。
  - スラッグ部自体の `_` や大文字・先頭ハイフン・空文字・総文字数超過（41 文字超）は引き続き `ValidationError` で拒否する。
- ユーザー名そのもの（`users.username`、SMB、Cloud-Init `ciuser`、ゲスト OS ユーザー）は変更せず元の `_` 付きのまま維持する。

### テスト観点

1. `tests/mlgate_core/test_validation.py`（`TestNormalizeVmName`）
   - `_` を含むユーザー名での自動連番（省略・空白・既存衝突スキップ）
   - スラッグのみ指定（`singup_009` + `singup-001` → `singup-009-singup-001`）
   - 正規化済みプレフィックス付き（`singup-009-train`）および生ユーザー名プレフィックス付き（`singup_009-train`）の正規化
   - 最大長境界（41 文字 OK / 42 文字 NG）
   - 不正入力拒否（`singup_009-`、`singup-009-`、`singup_009-Bad`、`singup_009-a_b`、`my_exp`）
2. `tests/mlgate_core/test_vms.py`
   - `_` を含むユーザー（`singup_009`）で `request_vm`（`name="singup-001"` および省略）・`clone_vm`・`rename_vm` が成功し、Proxmox には `singup-009-*` の VM 名、かつ `ciuser` / `guest_init` / `smb` には元の `singup_009` が渡ること
   - `singup-009` との VM 名衝突が既存のクラスタ全体一意チェックで安全に回避・拒否されること

### ドキュメント同期対象

- `src/mlgate_core/validation.py`（`normalize_vm_name` docstring）
- `specs/02_user_management_spec.md` §5.1
- `CHANGELOG.md`（`## [Unreleased]` → `### Fixed`）

### リスクと対策

- `foo_bar` と `foo-bar` が両方登録された場合、プレフィックス `foo-bar-` が一致する。`request_vm` / `clone_vm` / `rename_vm` はいずれもクラスタ全体の `existing_names` を参照しており、自動採番は未使用番号へスキップ、明示指定は `ConflictError` になるためデータ不整合は起きない。テストでも確認する。

## 段階 2〜3: テスト実装・機能実装

- `tests/mlgate_core/test_validation.py`（`TestNormalizeVmName`）および `tests/mlgate_core/test_vms.py`（`TestUnderscoreUsernameVmLifecycle`）にテストを先行追加し、期待どおり `ValidationError` で失敗（red）することを確認。
- `src/mlgate_core/validation.py` の `normalize_vm_name` を修正し、`username.replace("_", "-")` を VM 名プレフィックスに使うとともに、`prefix` / `raw_prefix`（`f"{username}-"`）の両プレフィックス付き入力を重複なしで正規化するようにした。
- テスト修正メモ: `test_vms.py` 初回記述時に `FakeHypervisor` の記録メソッド名を誤って `"run_guest_init"` と書いていたため、正しいメソッド名 `"configure_guest"` に修正。
- `just run` が green（pre-commit 全通過・544 passed / 10 skipped・pyright 0 errors）。

## 段階 4: 自己レビュー・リファクタリング

- `git diff` を通しで読み直し、以下を確認:
  - 仕様準拠・境界値（41 文字 OK / 42 文字 NG、空スラッグ、スラッグ内 `_` 拒否、`singup-009` との衝突回避・拒否）
  - 設計境界（`mlgate_core` の外部 I/O 非依存、`tests/test_layers.py` 通過）
  - 公開インターフェース不変、無関係な変更なし
- 追加のリファクタリング整理点はなし。

## 段階 5: ドキュメント同期

- `src/mlgate_core/validation.py` の `normalize_vm_name` docstring を更新。
- `specs/02_user_management_spec.md` §5.1 に `<dns-username>`（`_` → `-` 変換）の規則を明記。
- `CHANGELOG.md` の `## [Unreleased]` → `### Fixed` に追記。

