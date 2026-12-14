---
name: project-purpose
description: 共用 ML マシンを Discord から安全に占有・予約・運用するためのインフラソフトウェア（ml-infra）の目的と全体像
metadata:
  type: project
---

`MLShukai/ml-infra` は、社内メンバーと外部研究者が共用 ML マシン（GPU サーバー群）を Discord から自分で確保・解放し、安全に使い分けられるようにするインフラソフトウェアと構成管理のリポジトリ。

主な要素:

- **コントロールプレーン（`ml-gates`）**：Raspberry Pi（`192.168.200.2`）上で動作。Discord Bot、CLI アダプタ（`mlgatectl`）、SQLite レジストリ、定期処理、Prometheus / Alertmanager、restic バックアップを担う
- **マシン側エージェント（`agent/`）**：各 ML マシン上の `/usr/local/sbin/mlgate` と `/usr/local/sbin/mlgate-keys`（sshd `AuthorizedKeysCommand`）、`mlgate-tick.timer`、`mlgate-boot.service`
- **ネットワーク・共有・ストレージ**：ML セグメント `192.168.200.0/24`、外部アクセスは Tailscale の link-based node sharing（タグなし・キー期限無効）、NAS（UGREEN `192.168.200.11`）を NFSv3 で `/nas` にマウント
- **構成管理・監視・試験環境**：`machines.yaml`、`packages/base.yaml`、`alerts/`、`provision/`（pyinfra）、Proxmox VE + OpenTofu による使い捨て結合試験環境（`e2e/`）

関連: [[project-architecture]], [[project-specs-overview]]
