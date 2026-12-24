---
name: feedback-substantive-tests
description: 外部挙動を勝手に仮定したモック追試や静的ファイルの文言ミラーを書かず、実態のあるロジック・契約・実ローカル実行だけを検証する
metadata:
  type: feedback
---

テストは「壊れたときに本当の不具合を検出できる本質的・実質的な検証」に絞る。外部の動作をテスト側で勝手に仮定して出力を突き合わせるテストは検証にならないため書かない。

**Why:** 偽の OS / CLI シミュレータ（`FakeSshRunner` や大量の `fake-bin`）や Dockerfile / YAML / シェルスクリプトの文字列 grep は、実機での不具合を防げない一方で変更のたびにテスト修正だけを要求する。

**How to apply:**

- `sqlite3`（`SqliteRegistry(":memory:")`）や `ssh-keygen` のようにローカルで決定的に動く実体はモックせず本物を使う
- 設定ファイル・Dockerfile・`compose.*.yaml`・`justfile`・テンプレートの文言や実値リテラルをそのまま assert しない（必要なのはスキーマ検証と本番 IP 隔離などの不変条件のみ）
- `provision/` や `install.sh` の単体テストは純粋ロジック（ディスク破壊防止・VFIO/IOMMU 判定・YAML 生成・`0600` 権限・SQLite キャッシュ操作など）と実スクリプト実行に止め、OS 全体の構築や実 Proxmox/SMB 連携は E2E (`tests/e2e/test_scenarios.py`) と実機確認に委ねる
- アダプタ（Discord / CLI）のテストはアダプタ固有の境界・権限・ロック・確認ガード・永続 View に絞り、コアの全ユースケースを再演しない
- Fake 側にフォールバック等のロジックを再実装して、その自作結果を assert する循環テストを書かない
