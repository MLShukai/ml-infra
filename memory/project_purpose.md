---
name: project-purpose
description: 単体 Proxmox VE ノード群を束ねて Discord から独立 GPU VM をオンデマンド貸し出し・保存・複製・破棄するインフラソフトウェア（ml-infra）の目的と全体像
metadata:
  type: project
---

`MLShukai/ml-infra` は、社内メンバーと外部研究者（3〜4 人規模）が共用 GPU マシン群から Discord 経由で自分専用の VM をオンデマンドに確保し、完全な `sudo` 権限で安全に実験できるようにするインフラソフトウェアと構成管理のリポジトリ。

主な要素（2026-12-16 に **単体 Proxmox VE ノード群によるオンデマンド GPU VM 方式 v2.1** へ仕様確定。コードは旧 v1 から全面的に作り直す方針）:

- **コントロールプレーン（`ml-gate`）**：Raspberry Pi（`192.168.200.2`）で動作。Discord Bot、CLI（`mlgatectl`）、Proxmox 無人導入 HTTP サーバー（`POST /pve-install`）、SQLite レジストリ、Best-Fit 配置と厳密 FIFO 予約スケジューラ、期限切れ自動 `shutdown`、Prometheus / Alertmanager（`maintenance` 中ノードの死活抑止・Proxmox API 経由のプール容量公開）、Tailscale Subnet Router、restic 2 拠点バックアップを担う
- **仮想化ノード群（単体 Proxmox VE）**：Corosync クラスタは組まず各物理マシンを独立ノードとして API 統合（コンシューマ 2GPU 機はセット枠固定、サーバー級マルチ GPU 機は枚数別切り分け）。共通 USB 1 本（`--fetch-from http`）で無人導入し、3 階層ストレージ（システム `local-zfs` ／ 高速 `fast` ZFS ／ 大容量 `hdd` LVM-thin、すべてスクラッチ扱い）と Ubuntu 24.04 ベースの `default` / `desktop` / `raw` テンプレートを提供する
- **ネットワーク・ホーム直下ストレージ**：単一セグメント `192.168.200.0/22`（VM 固定 IP `.201.1〜203.254` は `/destroy` まで不変）。ML 専用 Tailnet ＋ Subnet Router ＋ Tailscale ACL と Proxmox Firewall で隔離。UGREEN NAS（`.200.11`、Btrfs 日次スナップショット）上で標準 Debian の Samba Docker コンテナ（`ml-smb` `.200.3`、macvlan 10GbE 直結）を動かし、ゲスト VM のホーム直下に `~/fast`・`~/hdd`・`~/nas`（個人永続）・`~/datasets`（Sticky Bit 共有）を直接マウントする

関連: [[project-architecture]], [[project-specs-overview]]
