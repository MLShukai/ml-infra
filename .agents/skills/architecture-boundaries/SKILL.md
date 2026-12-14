---
name: architecture-boundaries
description: ml-infra の設計境界と不変条件。コア（mlgate_core）とアダプタ（mlgate_adapters）の分離、マシン側 agent/ の標準ライブラリ限定・冪等性・flock 排他・シェル経由禁止、秘密情報と本番隔離。コア・アダプタ・agent・構成管理を設計・実装・レビューする前に読む。
---

# ml-infra 設計境界と不変条件

`ml-infra` の信頼性とテスト容易性を保つための不変条件。破る必要がある場合は必ずユーザーに確認し、理由を `memory/` に残す。

## 1. コアとアダプタの分離（`src/mlgate_core/` ⇄ `src/mlgate_adapters/`）

```
入口（Discord / CLI mlgatectl / 定期処理）
  ↓ Actor + 引数
コア（src/mlgate_core/）: ユースケース・状態遷移・検証・権限判定・純粋な render
  ↓ 差し替え口（抽象）
出口（src/mlgate_adapters/）: SQLite / SSH(mlgate) / Tailscale / Prometheus / Notifier / Clock / GitSource
```

- `src/mlgate_core/` は `discord`、`asyncssh`、`httpx`、`sqlite3`、`pyinfra`、`mlgate_adapters` を import しない
- ユースケースは `Actor`（誰が・どの権限で）と引数を受け取り、結果データを返す。Discord のオブジェクトを受け取らない
- 権限判定（`ml-user` / `ml-admin`、削除予定・削除済み拒否）はコアで行う。アダプタは事実（ロール有無など）を `Actor` に詰めるだけ
- 通知は `Notification` データ（論理宛先 `dm:<user>` / `channel:activity` / `channel:admin` 等）としてコアが生成し、`Notifier` に渡す
- 表示変換は純粋関数（`render(result) -> DiscordMessage`）とし、Discord なしでスナップショットテストできるようにする
- `ML_GATES_ENV` が `prod` 以外のときは、Bot 投稿の末尾に環境名（例: `[test]`）を付けて本番との取り違えを防ぐ

## 2. マシン側エージェント（`agent/`）の独立性

- **標準ライブラリのみ**：`agent/` 配下（`mlgate`、`mlgate-keys`）は各 ML マシンへ単体配置するため、Python 標準ライブラリ以外のサードパーティパッケージを import しない
- **占有状態の正本はマシン側**：`/etc/mlgate/state.json` を正本とし、`/etc/mlgate/state.lock` の `flock` で排他する。`ml-gates` が停止してもログイン制御・期限切れ・明け渡しはマシン単独で動き続ける
- **冪等性と JSON 出力**：`mlgate` の全サブコマンドは何度再実行しても安全（冪等）にし、標準出力は JSON で返す
- **コマンド注入防止**：外部コマンド（`useradd`、`systemctl`、`docker`、`apt-get`、`nvidia-smi` 等）は必ず引数リストで実行し、`shell=True` を使わない。パッケージ名・ユーザー名などの外部入力は正規表現で厳格に検証する
- **後方互換（自動更新時）**：`mlgate` はローリング更新中に新旧が混在しても壊れないよう、古い形式の `state.json` を読めるように保つ
- **判定ロジックの分離**：状態遷移・cgroup 解析・アクセス判定は純粋関数として切り出し、systemd / sshd なしで単体テストできるようにする

## 3. 秘密情報・権限・本番隔離

- **秘密情報は環境変数のみ**：`DISCORD_TOKEN`、`TS_OAUTH_CLIENT_ID`、`TS_OAUTH_CLIENT_SECRET`、`RESTIC_PASSWORD`、SSH 秘密鍵は git にも `config/<env>.toml` にも置かない（開発は `.env`、本番は `/etc/ml-gates/env` 権限 600）
- **最小権限の分離**：日常操作（占有・アカウント・パッケージ）は forced command 付きの `mlgate` アカウント経由に限り、構成管理・受け入れ用の `admin_user`（既定 `gop`）と混ぜない
- **本番隔離**：単体テスト・結合試験は本番セグメント（`192.168.200.0/24`）・本番 Discord・本番 Tailnet・本番 NAS に一切接続しない。開発の既定は `notifier = "console"` とする

## 検証手段

- `.agents/hooks/posttooluse-boundary-guard.py`：編集直後に境界違反候補を 1 回警告する
- `tests/test_layers.py`：AST 解析で `mlgate_core` の禁止 import および `agent/` の非標準ライブラリ import・`shell=True` を検査する
