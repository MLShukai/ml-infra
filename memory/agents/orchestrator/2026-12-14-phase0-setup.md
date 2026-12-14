# Phase 0: 開発コンテナ・権限ガード・依存と設定基盤の準備

日時: 2026-12-14
ブランチ: `chore/2026-12-14/setup-devcontainer-and-config`
開発フロー: `solo-dev-cycle`

## 段階 1: 計画

### 目的

1. ホスト環境（Debian 13）を汚さずに開発・テスト・型検査を完結できる Docker / Dev Container 環境（`.devcontainer/`、`compose.dev.yaml`）を整える。
2. `GOP-Co-Ltd/pcb-assembly` の `.claude/settings.json` で管理していた `deny` ガードを Antigravity の `.agents/hooks/`（`PreToolUse`）に移植し、ローカル権限設定の雛形 `.agents/permissions.example.json` を同梱する。
3. 選定したランタイム・開発依存を `pyproject.toml` / `uv.lock` に導入し、`specs/09_software_architecture.md` §3 に準拠する設定ローダ（`src/mlgate_adapters/config.py`）と環境設定テンプレート（`config/*.toml`、`.env.example`）、および宣言ファイルの初期枠（`machines.yaml`、`packages/base.yaml`、`alerts/mlgate.rules.yml`）を整備する。

### 公開インターフェース・契約

1. **`.agents/hooks.json` & `.agents/hooks/pretooluse-guard-command.py`**
   - `PreToolUse` の `matcher`: `"run_command|read_file|edit_file|write_file"`
   - `run_command` での `deny` 条件:
     - `pip install` 系（既存）
     - `git commit --no-verify` / `-n`（既存）
     - `git push` の `--force` / `-f` / `--force-with-lease` / `+refspec`
     - `git reset --hard`
     - `git clean` の `-f` / `--force`
     - `git checkout .` / `git checkout -- .`
     - `rm` の再帰＋強制削除（`-rf` / `-fr` / `-r -f` / `--recursive --force`）
     - `sudo`
     - `~/.ssh`（`$HOME/.ssh`、`/home/<user>/.ssh`、`/root/.ssh` を含む）への参照
   - `read_file` / `edit_file` / `write_file` での `deny` 条件:
     - `Path` 引数が `.ssh` ディレクトリまたはその配下を指す場合
2. **`src/mlgate_adapters/config.py`**
   - `type EnvironmentName = Literal["dev", "test", "prod"]`
   - `type NotifierKind = Literal["discord", "console", "memory"]`
   - `DiscordConfig(BaseModel)`: `guild_id`, `role_user`, `role_admin`, `channel_status`, `channel_activity`, `channel_commands`, `channel_admin`, `channel_alerts`（すべて `int | None = None`）
   - `PathsConfig(BaseModel)`: `registry_db: Path`, `machines_yaml: Path`, `base_packages_yaml: Path`, `alerts_dir: Path`, `nas_admin_root: Path | None = None`
   - `PrometheusConfig(BaseModel)`: `url: str`
   - `TailscaleConfig(BaseModel)`: `tailnet: str`, `api_base_url: str = "https://api.tailscale.com"`
   - `SshConfig(BaseModel)`: `agent_user: str = "mlgate"`, `admin_user: str = "gop"`, `private_key_path: Path | None = None`, `known_hosts_path: Path | None = None`
   - `BackupConfig(BaseModel)`: `local_repo: Path | None = None`, `remote_repo: str | None = None`
   - `AppSettings(BaseSettings)`:
     - `env: EnvironmentName`、`notifier: NotifierKind`、上記各セクション
     - 秘密情報フィールド: `discord_token`, `ts_oauth_client_id`, `ts_oauth_client_secret`, `restic_password`（すべて `SecretStr | None = None`。TOML ファイル内に書かれた場合は `ValueError` で拒否し、環境変数のみ受け付ける）
     - `env_tag` プロパティ: `prod` は `""`、`dev` / `test` は `"[dev]"` / `"[test]"`
     - `prod` 環境の検証: `notifier == "discord"` かつ `discord_token` が設定されていることを必須とする
   - `load_settings(env: EnvironmentName | None = None, *, config_dir: Path | None = None, environ: Mapping[str, str] | None = None) -> AppSettings`
3. **CLI エントリポイント骨格（`src/mlgate_adapters/cli.py`）**
   - `[project.scripts]` の `mlgatectl = "mlgate_adapters.cli:main"` が起動して `--version` / `--env` 設定検証を行える最小エントリポイント（未使用の抽象クラスは作らない）。

### テスト観点

- `tests/test_agent_hooks.py`:
  - `hooks.json` の matcher が `run_command|read_file|edit_file|write_file` を含むこと
  - `git push --force` / `-f` / `--force-with-lease`、`git reset --hard`、`git clean -fd`、`git checkout .`、`rm -rf` / `rm -fr` / `rm -r -f`、`sudo`、`cat ~/.ssh/id_ed25519` を `deny` すること
  - 通常の `git push origin feat/x`、`git reset HEAD~1`、`git checkout -b feat/x`、`rm file.txt` を `allow` すること
  - `read_file` / `edit_file` / `write_file` で `/home/gop/.ssh/config` や `~/.ssh/id_ed25519` を `deny` し、通常のワークスペース内パスを `allow` すること
- `tests/mlgate_adapters/test_config.py`:
  - `dev` 既定で `config/dev.toml` が読まれ、`notifier == "console"`、`env_tag == "[dev]"` になること
  - `ML_GATES_ENV=test` で `config/test.toml` が選ばれ、`env_tag == "[test]"` になること
  - `MLGATES_DISCORD__CHANNEL_ADMIN` などの環境変数でネスト項目を上書きできること
  - `DISCORD_TOKEN` 等の秘密情報が環境変数から `SecretStr` として読まれること
  - 秘密情報キーが誤って TOML ファイルに書かれていた場合に起動時エラーで拒否されること
  - `prod` 環境で `DISCORD_TOKEN` 未設定または `notifier != "discord"` の場合に検証エラーになること
  - リポジトリの `config/dev.toml`、`config/test.toml`、`config/prod.toml`、`packages/base.yaml`、`alerts/mlgate.rules.yml`、`machines.yaml` がすべて構文・スキーマどおり読み込めること
