---
name: architecture-boundaries
description: ml-infra の設計境界と不変条件。コア（mlgate_core）とアダプタ（mlgate_adapters）の分離、純粋 render、秘密情報と本番隔離。コア・アダプタ・構成管理を設計・実装・レビューする前に読む。
---

# ml-infra 設計境界と不変条件

`ml-infra` の信頼性とテスト容易性を保つための不変条件。破る必要がある場合は必ずユーザーに確認し、理由を `memory/` に残す。

## 1. コアとアダプタの分離（`src/mlgate_core/` ⇄ `src/mlgate_adapters/`）

```
入口（Discord / CLI mlgatectl / HTTP /pve-install / 定期処理）
  ↓ Actor + 引数
コア（src/mlgate_core/）: ユースケース・スケジューラ・状態遷移・検証・権限判定・純粋な render
  ↓ 差し替え口（Protocol）
出口（src/mlgate_adapters/）: SQLite / Hypervisor(Proxmox) / SmbGateway / Tailscale / Prometheus / Notifier / Clock / GitSource
```

- `src/mlgate_core/` は `discord`、`asyncssh`、`httpx`、`sqlite3`、`pyinfra`、`pydantic`、`pydantic_settings`、`yaml`、`mlgate_adapters` を import しない
- ユースケースは `Actor`（誰が・どの権限で）と引数を受け取り、結果データを返す。Discord のオブジェクトを受け取らない
- 権限判定（`ml-user` / `ml-admin`、削除予定・削除済み拒否）はコアで行う。アダプタは事実（ロール有無など）を `Actor` に詰めるだけ
- 通知は `Notification` データ（論理宛先 `dm:<user>` / `channel:activity` / `channel:admin` 等）としてコアが生成し、`Notifier` に渡す
- 表示変換は純粋関数（`render(result) -> DiscordMessage`）とし、Discord なしでスナップショットテストできるようにする
- `ML_GATE_ENV` が `prod` 以外のときは、Bot 投稿の末尾に環境名（例: `[test]`）を付けて本番との取り違えを防ぐ

## 2. 秘密情報・権限・本番隔離

- **秘密情報は環境変数のみ**：`DISCORD_TOKEN`、`TS_OAUTH_CLIENT_ID`、`TS_OAUTH_CLIENT_SECRET`、`RESTIC_PASSWORD`、`PVE_ADMIN_PASSWORD`、SSH 秘密鍵は git にも `config/<env>.toml` にも置かない（開発は `.env`、本番は `/etc/ml-gate/env` および `/etc/ml-gate/` 配下の `0600` ファイル）
- **ゲスト外での境界防御**：ゲスト VM 内では `sudo` を開放し、ネットワーク・ストレージ隔離は Proxmox Host Firewall、Tailscale ACL、`ml-smb`（`.200.3`）の個人認証＋Sticky Bit で強制する
- **本番隔離**：単体テスト・結合試験は本番セグメント（`192.168.200.0/22`）・本番 Discord・本番 Tailnet・本番 NAS に一切接続しない。開発の既定は `notifier = "console"` とする

## 検証手段

- `.agents/hooks/posttooluse-boundary-guard.py`：編集直後に境界違反候補を 1 回警告する
- `tests/test_layers.py`：AST 解析で `mlgate_core` の禁止 import およびトップレベル import を検査する
