---
name: project-architecture
description: ml-infra のソフトウェア構成と不変条件（コアとアダプタの分離、agent/ の標準ライブラリ限定・マシン側正本・冪等・flock、秘密情報と本番隔離）
metadata:
  type: project
---

`specs/` の設計方針に基づく不変条件:

1. **コアとアダプタの分離**：`src/mlgate_core/` はユースケース・状態遷移・検証・権限判定・純粋な表示変換（`render(result) -> DiscordMessage`）のみを持つ。`discord`・`asyncssh`・`httpx`・`sqlite3`・`pyinfra`・`mlgate_adapters` を import しない
2. **差し替え口（出口）**：`Registry`（SQLite）、`MachineAgent`（SSH → `mlgate`）、`Tailscale`（HTTP API）、`Metrics`（Prometheus HTTP API）、`Notifier`（Discord / console / memory）、`Clock`、`GitSource` を注入し、Discord や実機なしで単体テストできるようにする
3. **マシン側 `agent/` の独立性**：
   - Python 標準ライブラリのみで実装（サードパーティ依存禁止）
   - 占有状態の正本はマシン側の `/etc/mlgate/state.json` に置き、`/etc/mlgate/state.lock` の `flock` で排他する
   - 全サブコマンドは冪等かつ JSON 出力。外部コマンドは配列渡しとし `shell=True` を禁止する
   - 自動更新の移行中に壊れないよう、旧形式の `state.json` を読める後方互換を保つ
4. **設定と秘密情報**：`ML_GATES_ENV`（`dev` / `test` / `prod`）で `config/<env>.toml` を `pydantic-settings` で読み込み、秘密情報は環境変数（`.env` / `/etc/ml-gates/env`）のみ。`prod` 以外では投稿末尾に環境名を付与する
5. **技術選定**：Python 3.12+（`uv`）、`pyright` strict（`src/`・`agent/`）、`ruff`、`pytest`。Slurm や systemd userdb は不採用とし、sshd `AuthorizedKeysCommand`・`useradd`・systemd cgroup・Docker・Prometheus/Alertmanager・pyinfra・restic を組み合わせる

関連: [[project-purpose]], [[project-specs-overview]]
