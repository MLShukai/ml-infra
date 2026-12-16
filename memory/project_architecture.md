---
name: project-architecture
description: ml-infra v2.1 のソフトウェア構成と不変条件（コアとアダプタの分離、単体 Proxmox API・ml-smb・無人導入 HTTP、ゲスト外境界防御、旧 v1 からのクリーンな作り直し）
metadata:
  type: project
---

`specs/`（v2.1 単体 Proxmox VE オンデマンド GPU VM 方式）の設計方針に基づく不変条件:

1. **コアとアダプタの分離**：`src/mlgate_core/` はユースケース・スケジューリング（Best-Fit 配置・`allow_flavors`・厳密 FIFO 予約）・無人導入 `answer.toml` 生成とロック判定・状態遷移・検証・権限判定・純粋な表示変換（`render(result) -> DiscordMessage`）のみを持つ。`discord`・`httpx`・`asyncssh`・`sqlite3`・`yaml`・`pydantic`・`pyinfra`・`mlgate_adapters` を import しない
2. **差し替え口（出口）**：`Registry`（SQLite）、`Hypervisor`（単体 Proxmox VE HTTP API）、`SmbGateway`（`ml-smb` 標準 Debian Samba のアカウント・領域管理）、`Tailscale`（招待・Policy ACL API）、`Metrics`（Prometheus HTTP API + `file_sd`）、`Notifier`（Discord / console / memory）、`Clock`、`GitSource` を注入し、実機なしで単体テストできるようにする
3. **ゲスト自由度とゲスト外での境界防御**：VM 内では `sudo NOPASSWD: ALL` とホーム直下直接マウント（`~/fast`・`~/hdd`・`~/nas`・`~/datasets`）を提供し、境界防御はすべてゲスト外（Tailscale ACL、Proxmox ホスト側 VM Firewall、`ml-smb` の利用者別 SMB 認証＋`datasets` Sticky Bit）で強制する
4. **設定と秘密情報**：`ML_GATE_ENV`（`dev` / `test` / `prod`）で `config/<env>.toml` を読み込み、秘密情報は環境変数のみ。本番セグメント（`192.168.200.0/22`）・本番 Discord・本番 Tailnet・本番 NAS にはテストから一切触れない
5. **クリーンな作り直し方針**：旧 v1（ベアメタル相乗り＋`agent/`）のコードは互換シムを残さず新設計で全面的に作り直す

関連: [[project-purpose]], [[project-specs-overview]]
