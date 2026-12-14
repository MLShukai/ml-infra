---
name: project-specs-overview
description: specs/ 配下の仕様書一覧と各ファイルの担当範囲
metadata:
  type: project
---

`specs/` 配下の設計仕様書の一覧（2026-12-14 にファイル名と本文見出しのずれを修正済み）。

| ファイル名                          | 内容                                         |
| ----------------------------------- | -------------------------------------------- |
| `specs/01_resources.md`             | マシンリソース（ネットワーク・タグ・マシン定義） |
| `specs/02_user_management_spec.md`  | ユーザー管理システム 仕様書                  |
| `specs/03_package_spec.md`          | パッケージ管理 仕様書                        |
| `specs/04_status_spec.md`           | `/status` と監視 仕様書                      |
| `specs/05_discord_spec.md`          | Discord のチャンネルと表示 仕様書            |
| `specs/07_test_environment.md`      | 試験環境 計画（Proxmox VE / OpenTofu）       |
| `specs/08_core_tools.md`            | 既存ソフトと基本ツールの使い分け             |
| `specs/09_software_architecture.md` | ソフトウェア構成（コア・アダプタ分離、設定） |
| `specs/10_machine_onboarding.md`    | マシンの受け入れと取り外し                   |
| `specs/11_remote_desktop.md`        | リモートデスクトップ（RDP / Sunshine）       |
| `specs/12_user_guide.md`            | 利用者向けの案内                             |

※ `06_investigations.md`（調査事項メモ）は現在リポジトリに未配置。
