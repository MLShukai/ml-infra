---
name: project-specs-overview
description: specs/ 配下の仕様書一覧と各ファイルの担当範囲
metadata:
  type: project
---

`specs/` 配下の設計仕様書の一覧（2026-12-16 に単体 Proxmox VE オンデマンド GPU VM 方式 v2.1 へ全面改訂）。

| ファイル名                          | 内容                                                                 |
| ----------------------------------- | -------------------------------------------------------------------- |
| `specs/01_resources.md`             | マシンリソースとネットワーク（単体 Proxmox 構成、`/22` 単一セグメント、VM 固定 IP、3 階層ストレージ、Flavor） |
| `specs/02_user_management_spec.md`  | ユーザー・VM ライフサイクル管理（`/request` `/shutdown` `/start` `/extend` `/clone` `/destroy`、ホーム直下マウント、`ml-smb`） |
| `specs/03_vm_templates.md`          | ゲスト VM テンプレート（Ubuntu 24.04 ベースの `default` / `desktop`、NVIDIA・AMD 自動分岐、GPU 電力制限、Cloud-Init） |
| `specs/04_status_spec.md`           | `/status` と監視（ノード空き GPU 表示、自分の VM 一覧、3 階層ストレージ・ゲスト GPU メトリクス、アラート） |
| `specs/05_discord_spec.md`          | Discord のチャンネルと表示（常設ボード、ephemeral 返信、DM・アクティビティ通知） |
| `specs/07_test_environment.md`      | 試験環境 計画（単体テスト、使い捨て単体 Proxmox VE ＋ `t-smb` による E2E 結合試験、実機確認） |
| `specs/08_core_tools.md`            | 既存ソフトと基本ツールの使い分け（単体 Proxmox + HTTP 無人導入 + 3 階層ストレージ + `ml-smb` 選定理由） |
| `specs/09_software_architecture.md` | ソフトウェア構成（コア・アダプタ分離、`Hypervisor` / `SmbGateway` ポート、全面作り直し構成） |
| `specs/10_machine_onboarding.md`    | Proxmox ノードの無人導入・受け入れ・取り外し（共通 USB `--fetch-from http`、追加プール・VFIO・テンプレート構築） |
| `specs/11_remote_desktop.md`        | リモートデスクトップ（`desktop` VM 内の GNOME Wayland / RDP / Sunshine） |
| `specs/12_user_guide.md`            | 利用者向けの案内（1 画面ガイド、ホーム直下 `~/fast`・`~/hdd`・`~/nas`・`~/datasets` の説明） |
