# asyncssh の CryptographyDeprecationWarning (DSA deprecated) 修正

## 段階 1: 計画

### 現象と原因

- 症状: `ml-gate` / `mlgatectl` 起動時に stderr（journald）へ以下が計 5 件（ソース行込み 10 行）出力される。
  - `asyncssh/crypto/misc.py:32, 36`: `CryptographyDeprecationWarning: DSA is deprecated ...`
  - `asyncssh/crypto/dsa.py:34, 35, 36`: `CryptographyDeprecationWarning: DSA is deprecated ...`
- 原因: `uv.lock` の `cryptography==51.0.1` が DSA モジュール／型を非推奨化した一方、`asyncssh==2.24.2` が import 時に `dsa` を参照しているため。
- 影響経路: `mlgate_adapters/smb/client.py` と `provision/node_onboard/ssh.py` がトップレベルで `asyncssh` を import しており、`mlgate_adapters/runtime.py` 経由で `ml-gate`・`mlgatectl` の両方が起動時に警告を出す。

### 対応方針

- **採用案**: `pyproject.toml` の下限を `asyncssh>=2.25.0` に引き上げ、`uv lock --upgrade-package asyncssh` で `uv.lock` を更新する。
  - 上流の `asyncssh` v2.25.0（2026-12-18 リリース）で `misc.py` の `TYPE_CHECKING` 化と `dsa.py` の `warnings.catch_warnings()` 抑止により根本修正済み。
  - あわせて複数のセキュリティ修正（GHSA-jj57-9jvc-83pj, GHSA-vcj6-jq49-2h62, GHSA-3w6p-2j3q-9pfx、秘密鍵ファイル権限、CBC timing oracle）も取り込める。
- **不採用案**: `mlgate_adapters/daemon.py` 等に `warnings.filterwarnings` を追加する案。
  - 理由: 上流で解消済みなのにグローバル抑止を入れると、自コードや他ライブラリの正当な非推奨警告まで隠す恐れがある。
- **v2.25.0 破壊的変更の影響確認**:
  - `ssh-rsa` (SHA-1) 既定無効化 / `ssh-dss` 証明書拒否: 当リポジトリの接続先は Debian 12 / Ubuntu 24.04 / Proxmox VE 8–9（Ed25519 / RSA-SHA2 / ECDSA）であり影響なし。ただしレガシー機器へ接続する場合は要注意。
  - サーバー側接続・認証制限 / `validate_sshsig()` / `write_private_key()` 権限 / 複数ファイル client config 展開: `ml-infra` では未使用（`asyncssh.connect` クライアントのみ）。

### 公開インターフェース

- 変更なし（Python API・CLI・Discord・設定スキーマ・JSON 契約すべて不変）。
- 依存関係制約のみ変更: `pyproject.toml` の `"asyncssh>=2.18"` → `"asyncssh>=2.25.0"`。

### 実装ステップ

1. 回帰テスト追加（`tests/mlgate_adapters/daemon/test_daemon.py`）: クリーンなサブプロセスで `mlgate_adapters.daemon` を import し、stderr に `CryptographyDeprecationWarning` が出ないことを検証（`asyncssh 2.24.2` で red 確認）。
2. `pyproject.toml` と `uv.lock` を `asyncssh>=2.25.0` に更新し、`uv sync`。
3. `just run`（format → test → type）と `mlgate_adapters.cli` / `provision.node_onboard` import 確認を green にする。
4. 自己レビュー（`git diff origin/main...HEAD` 確認、設計境界・不要変更なし）。
5. `CHANGELOG.md`（`## [Unreleased]` → `### Fixed`）と本記録ファイルを更新し、`just run` 再確認。
6. コミット・push・PR 作成（merge や worktree 削除はしない）。

### リスク

- `asyncssh` 2.25.0 のアップグレードノートにある `ssh-rsa`（SHA-1）既定無効化により、万一古い SSH サーバーにのみ接続する環境では接続失敗する可能性がある。実機（`ml-gate` / `ml-smb` / Proxmox VE）への適用後に `ml-gate` の起動・定期処理および SSH 疎通確認が推奨される（PR 本文にも明記する）。

## 段階 2: テスト実装

- `tests/mlgate_adapters/daemon/test_daemon.py` の `TestDaemonMainCli` に `test_import_daemon_emits_no_cryptography_deprecation_warnings` を追加。
- クリーンなサブプロセスで `import mlgate_adapters.daemon` を実行し、`returncode == 0` かつ stderr に `CryptographyDeprecationWarning` が含まれないことを検証。
- `asyncssh 2.24.2` 環境で red（`asyncssh/crypto/misc.py:32` 等の警告を検出して失敗）を確認。

## 段階 3: 機能実装

- `pyproject.toml` の `"asyncssh>=2.18"` を `"asyncssh>=2.25.0"` に変更し、`uv lock --upgrade-package asyncssh && uv sync --frozen` で `asyncssh 2.24.2` → `2.25.0` に更新。
- 確認: `mlgate_adapters.daemon` / `mlgate_adapters.cli` / `mlgate_adapters.smb` / `provision.node_onboard` の import で DSA 関連警告 0 件。
- `just run`: `pre-commit run -a` 全通過、`pytest -v --cov` 465 passed / 10 skipped / 1 warning（`discord/player.py:30` の `audioop` のみ）、`pyright` 0 errors / 0 warnings / 0 informations。

## 段階 4: リファクタリング・自己レビュー

- `git diff`（`pyproject.toml`, `uv.lock`, `tests/mlgate_adapters/daemon/test_daemon.py` の 3 ファイル、+17/-5 行）を通しで確認。
- 仕様準拠・設計境界（`mlgate_core/` 無変更）・秘密情報と本番隔離・安全性（`subprocess.run` 配列渡し）・最小差分のいずれも問題なし。読み直したが整理点なし。

## 段階 5: ドキュメント

- `CHANGELOG.md` の `## [Unreleased]` → `### Fixed` に `asyncssh` 2.25.0 更新と `ssh-rsa`/`ssh-dss` 既定無効化の注記を追記。
- `README.md`・`specs/`・`AGENTS.md`・skill への影響なし（依存バージョン変更のみ）。
