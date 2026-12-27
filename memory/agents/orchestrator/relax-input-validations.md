# 入力バリデーション全体の技術的制約基準への見直し

- ブランチ: `fix/2026-12-27/relax-input-validations`
- Worktree: `.agents/worktrees/relax-input-validations`

## 段階 1: 計画

### 背景・全体監査

`VM 名 'g_s_n' は英小文字・数字で始まり、英小文字・数字・'-' の 1〜31 文字にしてください` の事象を契機に、`src/`・`provision/` 全体の入力バリデーションを技術的制約（Linux/POSIX・Proxmox VE・RFC 1123・Samba・OpenSSH・Discord）と突き合わせて監査した。

| 対象 | 現行制約 | 実際の技術的制約 | 見直し方針 |
| --- | --- | --- | --- |
| **VM 名** (`VM_NAME_RE`, `VM_SLUG_RE`, `normalize_vm_name`) | 全体 3〜41 文字・スラッグ 1〜31 文字、スラッグの `_` / 大文字を拒否、末尾 `-` がすり抜けて Proxmox 400 の恐れ | Proxmox VE `pve_verify_dns_name` / RFC 1123 単一 DNS ラベル: **1〜63 文字**、`[a-z0-9-]`、先頭・末尾は `[a-z0-9]`（大文字不区別） | 全体・スラッグとも **最大 63 文字**（人工的な 31/41 文字上限を撤廃）、入力の `_` → `-` かつ小文字化で正規化（例: `g_s_n` → `<user>-g-s-n`、`My_Exp` → `<user>-my-exp`）。先頭・末尾 `-` は Proxmox 制約どおり拒否 |
| **ユーザー名** (`USERNAME_RE`, `RegisterModal`, `mlgate-guest-init.sh`, `mlgate-desktop-init.sh`, `entrypoint.sh`) | **2〜21 文字** (`^[a-z][a-z0-9_-]{1,20}$`) | Linux `useradd` (`shadow-utils` / `utmp.h` `UT_NAMESIZE`): **1〜32 文字**、先頭 `[a-z]`、`[a-z0-9_-]`（Samba は大文字小文字不区別のため小文字統一） | **1〜32 文字** (`^[a-z][a-z0-9_-]{0,31}$`) に拡張。`RegisterModal` と `provision/` 3 スクリプトも同期 |
| **期間パース** (`parse_duration`, `REQUEST_DURATION_RE`) | `/request`・`/start`・`/extend` で `m`（分）と大文字単位を拒否（`/config` の `request.min_duration` は `m` 許可で自己矛盾） | 内部は秒整数で扱い、実範囲は `request.min_duration`〜`request.max_duration` で制御 | 大文字小文字を区別せず **`m / h / d / w`** を共通受理（`allow_minutes` 分岐を廃止して `DURATION_RE` に統一）。`allow_seconds=True` 時は `s / m / h / d / w` |
| **SSH RSA 鍵長** (`parse_ssh_keys`) | 3072 bit 未満を拒否（既存の RSA 2048 bit 鍵を弾く） | OpenSSH 9.x / GitHub / NIST SP 800-57: **2048 bit 以上**が標準サポート（1024 bit 以下・`ssh-dss` は非推奨/廃止） | 最小長を **2048 bit** に緩和（1024 bit 以下とオプション付き鍵・`ssh-dss` は引き続き拒否） |
| **ノード名** (`machines.py` `_NODE_NAME_RE`) | 1〜63 文字だが末尾 `-` を許容 | Proxmox ノード名 / RFC 1123: 1〜63 文字、先頭・末尾 `[a-z0-9]` | `^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$` に揃える |
| **メール** (`validate_ts_email`) | 形式は既に緩やか、末尾に到達不能な `if not local:` あり | RFC 5322（ローカル部 + `@` + ドメイン） | 冗長なデッドコード削除のみ |
| **その他（維持）** | UID `20000..59999`、VMID `100..8999`、IP プール、デスクトップ一時 PW ≥ 8、`disk_gb ≥ 10`、`/config` 可変上限 | 明確な技術的・運用的根拠あり | 変更なし |

### 公開インターフェース・仕様

- `USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")`（1〜32 文字）
- `VM_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")`（1〜63 文字、RFC 1123 単一ラベル）
- `VM_SLUG_RE = VM_NAME_RE`（スラッグ単体の 31 文字上限を撤廃し、最終 VM 名 63 文字以内で統一）
- `normalize_vm_name(username, raw_name, existing_names) -> str`:
  - `prefix = f"{username.lower().replace('_', '-')}-"`
  - `raw_name` 省略 / 空白: `f"{prefix}{idx}"` の未使用最小連番
  - `raw_name` 指定時: `normalized = raw_name.strip().lower().replace("_", "-")` とし、`normalized.startswith(prefix)` ならプレフィックスを除去して `slug` を得る。`slug` が空または `VM_SLUG_RE` 不一致なら `ValidationError`、`candidate = f"{prefix}{slug}"` が `VM_NAME_RE` 不一致（63 文字超など）なら `ValidationError`
- `parse_ssh_keys`: RSA 最小長を `2048` bit に変更（`MIN_RSA_BITS = 2048`）
- `parse_duration(raw: str, *, allow_seconds: bool = False, allow_zero: bool = False) -> int`:
  - 0.x のため冗長な `allow_minutes` 引数と `CONFIG_DURATION_RE` を廃止し、`REQUEST_DURATION_RE = re.compile(r"^(\d+)([mhdw])$")`（`m / h / d / w`）と `GRACE_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")`（`s / m / h / d / w`）に整理。入力は大文字小文字を区別しない（`.strip().lower()`）
- `RegisterModal.username`: `min_length=1, max_length=32`
- `provision/node_onboard/mlgate-guest-init.sh`・`provision/node_onboard/mlgate-desktop-init.sh`・`provision/smb_container/entrypoint.sh`: ユーザー名正規表現を `[a-z][a-z0-9_-]{0,31}` に統一

### テスト観点

1. `tests/mlgate_core/test_validation.py`:
   - ユーザー名 1 文字（`"a"`）・32 文字（`"a" * 32`）を受理、33 文字（`"a" * 33`）・空文字・大文字・数字始まり・予約語を拒否
   - VM 名: `g_s_n` → `alice-g-s-n`、`My_Exp_01` → `alice-my-exp-01`、`SINGUP_009-G_S_N` → `singup-009-g-s-n`、63 文字ちょうど受理（5 文字ユーザー + 57 文字スラッグ、32 文字ユーザー + 30 文字スラッグ）、64 文字拒否、末尾 `-`/`_`・先頭 `-`/`_`・空スラッグ・スペース・非 ASCII を拒否
   - SSH RSA 鍵: 2048 bit 受理、4096 bit 受理、1024 bit 拒否
   - 期間パース: `30m`・`90m`・`1H`・`2D`・`1W` をデフォルト受理、`10s` は `allow_seconds=True` のみ受理、`0` は `allow_zero=True` のみ受理
2. `tests/mlgate_core/test_vms.py`:
   - `request_vm` で `name="g_s_n"` が `singup-009-g-s-n` で通ること、`extend_vm` で `30m` が通ること
3. `tests/mlgate_core/test_users.py`・`tests/mlgate_core/conftest.py`:
   - RSA 1024 bit が登録拒否され、2048 bit は受理されること
4. `tests/mlgate_adapters/smb/test_smb_gateway.py`:
   - 1 文字・32 文字ユーザー名を受理、33 文字拒否
5. `tests/mlgate_core/test_machines.py`:
   - ノード名の末尾 `-` を拒否

### ドキュメント同期対象

- `specs/02_user_management_spec.md` §5.1 / §6（ユーザー名 `1〜32` 文字、VM 名 `63` 文字・`_`/大文字の正規化、SSH RSA `2048` bit、期間 `m/h/d/w`）
- `docs/user-guide.md`（ユーザー名 `1〜32` 文字、期間 `m/h/d/w`）
- `CHANGELOG.md`（`## [Unreleased]`）

### リスク・運用メモ

- 既存の Proxmox VM テンプレート（Debian 13）に焼き込み済みの `mlgate-guest-init.sh` / `mlgate-desktop-init.sh` は次回のテンプレート再構築（7 日周期または `mlgatectl node rebuild-templates`）まで旧正規表現 `{1,20}` のままになる。既存の 2〜21 文字ユーザーには影響なし。1 文字や 22〜32 文字の新規ユーザーがすぐ VM を作る場合はテンプレート再構築が必要。
- `ml-smb` の `entrypoint.sh` は `ml-smb-updater` により自動再ビルドされる。

## 段階 2〜3: テスト実装・機能実装

- `tests/mlgate_core/test_validation.py`・`test_vms.py`・`test_users.py`・`test_machines.py`・`conftest.py`・`tests/mlgate_adapters/smb/test_smb_gateway.py` を先行更新し、21 件が期待どおり失敗（red）することを確認。
- `src/mlgate_core/validation.py`・`machines.py`、`src/mlgate_adapters/discord/modals.py`、`provision/` 3 スクリプトを実装。
- テスト調整メモ: `tests/mlgate_core/test_vms.py` の `TestRenameVm.test_rename_rejects_invalid_and_identical_names` が旧仕様の `"UPPER"`・`"a" * 36` をエラー前提としていたため、新仕様に合わせて `"-bad"`・`"bad-"`・`"my exp"`・`"a" * 58`・`"TWO"` に更新。
- `just run` 全通過（569 passed / 10 skipped・pyright 0 errors）。

## 段階 4: 自己レビュー・リファクタリング

- `git diff` を通しで読み直し、外部参照のない重複定数 `VM_SLUG_RE = VM_NAME_RE` を削除して `VM_NAME_RE` に統一。
- 設計境界（`mlgate_core` の外部 I/O 非依存）、秘密情報隔離、無関係な変更なしを確認。

## 段階 5: ドキュメント同期

- `specs/02_user_management_spec.md` §5.1 / §6、`docs/user-guide.md`、`CHANGELOG.md` を更新。
