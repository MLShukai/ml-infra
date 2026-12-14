---
name: project-specs-overview
description: specs/ 配下のファイル名と実際の内容（見出し）の対応表
metadata:
  type: project
---

2026-12-14 の初期セットアップ時点で、`specs/` に置かれているファイル名と本文の見出し（他ファイルからの参照名）がずれている。仕様を読む際は下表で実体を確認する（ファイル名のリネームはユーザー判断とする）。

| 現在のファイル名                  | 実際の見出し（中身）                         | 本文中の参照名                |
| --------------------------------- | -------------------------------------------- | ----------------------------- |
| `specs/01_resources.md`           | 利用者向けの案内（下書き v0.1）              | `12_user_guide.md`            |
| `specs/02_user_management_spec.md`| リモートデスクトップ（叩き台 v0.1）          | `11_remote_desktop.md`        |
| `specs/03_package_spec.md`        | マシンの受け入れと取り外し（叩き台 v0.2）    | `10_machine_onboarding.md`    |
| `specs/04_status_spec.md`         | パッケージ管理 仕様書（叩き台 v0.3）         | `03_package_spec.md`          |
| `specs/05_discord_spec.md`        | ユーザー管理システム 仕様書（叩き台 v0.10）  | `02_user_management_spec.md`  |
| `specs/06_investigations.md`      | Discord のチャンネルと表示 仕様書（v0.3）    | `05_discord_spec.md`          |
| `specs/08_core_tools.md`          | `/status` と監視 仕様書（叩き台 v1.0）       | `04_status_spec.md`           |
| `specs/09_software_architecture.md`| マシンリソース                              | `01_resources.md`             |
| `specs/10_machine_onboarding.md`  | 試験環境 計画（叩き台 v0.3）                 | `07_test_environment.md`      |
| `specs/11_remote_desktop.md`      | ソフトウェア構成（叩き台 v0.1）              | `09_software_architecture.md` |
| `specs/12_user_guide.md`          | 既存ソフトと基本ツールの使い分け             | `08_core_tools.md`            |

※ 調査事項メモ（`06_investigations.md` の実体）は現在リポジトリに未配置。
