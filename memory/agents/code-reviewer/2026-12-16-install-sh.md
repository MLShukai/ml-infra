# `install.sh` / `justfile` コントロールプレーン導入ワークフロー レビュー

## verdict: approve

初回レビューで指摘した `must-fix` 5 件・`should-fix` 4 件がすべて適切に解消されており、仕様準拠・特権境界と秘密情報の安全性・設計境界・テストの決定性・フォーマット／型検査の全観点でマージ可能な状態であることを確認した。

## 解消確認済みの項目（初回レビュー指摘）

- **must-fix #1 解消**: `run_with_env_priv` (`install.sh:136-168`) と全呼び出し箇所 (`install.sh:731, 809, 825, 827, 832, 834, 843, 904, 907, 924`) の引数が一致し、あわせて `MLGATES_ETC_DIR` / `MLGATES_OPT_DIR` / `MLGATES_VAR_DIR` を `unset` してから `mlgatectl` / `load_settings()` を起動することで `AppSettings` (`extra="forbid"`) との衝突も防がれている。
- **must-fix #2 解消**: `stage_backup_init` (`install.sh:744-803`) が `sftp://` URL（カスタムポート `-P` 含む）および `sftp:user@host:/path` の双方を解析し、リモートシェル `ssh ... mkdir -p` ではなく `sftp -b -` バッチ疎通確認＋`restic init` を使うようになったため、`docs/operator-setup.md:85` の `ForceCommand internal-sftp` / `command="internal-sftp"` 制限アカウントと整合している。
- **must-fix #3 解消**: `stage_python` (`install.sh:479-533`) で `${UV_INSTALL_DIR}/uv` 導入・`UV_PYTHON_INSTALL_DIR="${MLGATES_OPT_DIR}/python"` (`chmod -R a+rX`)・冪等な `ensure_git_safe_directory` を構成し、`render_unit` (`install.sh:264-293`) にも `PATH`・`UV_PROJECT_ENVIRONMENT`・`UV_PYTHON_INSTALL_DIR` が設定された。
- **must-fix #4 解消**: `install.sh` (`load_env_from_content` / `run_with_env_priv`) と `justfile` (`ctl`) の双方が bash `source` を廃止し、シェル展開を行わない `KEY=VALUE` リテラルパーサに統一された。`render_alertmanager` (`install.sh:333-345`) も非特権読み取り不可時に `read_env_priv` (`run_priv`) へフォールバックする。
- **must-fix #5 & should-fix #1〜#4 解消**: `tests/test_install_sh.py` のフォーマット修正、`python` / `backup-init`（SFTP 専用・ポート付き URL・特殊文字パスワード・冪等再実行）/ `check` / `SUDO` シム経由の `0600` env 読み取り / `just --dotenv-path /dev/null ctl` の単体テスト追加（計 22 件）、`write_file_priv` の `EXIT` トラップ一時ファイル削除、`render_unit` の `ExecStart` 統一、`stage_backup_init` / `just ctl` の venv・env 事前検証、`stage_monitoring` の二重起動解消を確認した。

## must-fix

（なし）

## should-fix

（なし）

## nit

（なし）

## 検証結果

- `just run`: **pass**
  - `just format` (`uv run pre-commit run -a`): 23/23 hooks passed
  - `just test` (`uv run pytest -v --cov`): 539 passed, 16 skipped（うち `tests/test_install_sh.py` 22 passed）
  - `just type` (`uv run pyright`): 0 errors, 0 warnings (0 info diagnostics)
