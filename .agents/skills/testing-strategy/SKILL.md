---
name: testing-strategy
description: ml-infra のテスト戦略。3 段階テスト（単体・結合・実機）、外部 I/O の差し替え（Clock / 一時 SQLite / 偽アダプタ）、render スナップショット・Discord 契約テスト、決定性の維持、tests/ レイアウト、マーカー規約。テストを書く・壊れたテストを調査する前に読む。
---

# ml-infra テスト方針

## 3 段階の検証

1. **単体・契約テスト（`just test` / PR の CI）**：コアのユースケース・スケジューラ・状態遷移・検証・権限、`render` のスナップショット、Discord / Proxmox / HTTP / SMB / Tailscale / Prometheus アダプタの契約テスト、hook と import 層の検査。Discord や実マシンなしで数秒で完了する
2. **結合試験（`@pytest.mark.e2e` / Proxmox VE 上の VM 群）**：`mlgatectl`（CLI アダプタ）経由で `t-gate`・`t-smb`・使い捨て単体 Proxmox VE（`local-zfs` + `fast` + `hdd`）・Debian 13 VM・Prometheus/Alertmanager・restic を検証する
3. **実機確認**：本物の GPU マシン 1 台での無人 Proxmox 導入・VFIO パススルー着脱・`desktop` VM（RDP / Sunshine）確認

## 基本原則

- **公開インターフェースと観測可能な振る舞いをテストする**：内部実装の詳細や private 関数（`_` prefix）を直接テストしない
- **決定性**：壁時計 (`datetime.now()` / `time.time()`) や実ネットワークに依存しない。進められる `Clock`、一時 SQLite、偽の `Hypervisor` / `SmbGateway` / `TailscaleClient` / `MetricsClient` / `Notifier` を注入して再現可能にする
- **本番隔離**：テストコードに本番 IP（`192.168.200.*`）や実トークンを書かない
- **冪等性の検証**：受け入れ処理やプロビジョニング、同期処理は、同じ入力を 2 回実行しても壊れないこと・同じ結果になることを確かめる
- **クラス集約**：テストは `class TestXxx:` にまとめる。テスト関数に戻り値の型アノテーションは不要
- **複数パラメータ**：`@pytest.mark.parametrize` を使う
- **例外検証**：メッセージは substring で検証する（`assert "expected" in str(exc.value)`）

## テストレイアウト

`tests/` は `src/` と `provision/` の構成に対応する。

```
src/mlgate_core/<module>.py      ↔ tests/mlgate_core/test_<module>.py
src/mlgate_adapters/<pkg>/...    ↔ tests/mlgate_adapters/<pkg>/test_...
provision/<pkg>/...              ↔ tests/provision/test_...
```

横断的な検査ファイル：

- `tests/test_layers.py`：AST 解析で `mlgate_core` の外部 I/O 非依存とトップレベル import を検査する
- `tests/test_agent_hooks.py`：`.agents/hooks/` の振る舞いを検証する

## マーカー

- `--strict-markers` が有効。新しいマーカーは `pyproject.toml` の `[tool.pytest.ini_options].markers` に登録してから使う
- `slow`：時間のかかるテスト。`just test-fast` で除外、`just test` / `just run` で実行
- `e2e`：Proxmox VM 環境が必要な結合試験。通常の単体テストと分離する

## 何をテストするか / しないか

### 書く

- 状態遷移（ノード `pending_install`→`installing`→`onboarding`→`active`→`retiring`→`retired`、VM `create_queued`→`running`→`stopped`→`start_queued`→`destroyed`、利用者削除予定→復元→実行）
- スケジューラ（Best-Fit 配置、`allow_flavors`、厳密 FIFO 予約引き当て、固定 IP 採番・維持・解放）
- 入力検証（ユーザー名、VM 名、SSH 公開鍵、期間パース、`machines.yaml` スキーマ、スコープ解決）
- 権限判定（`ml-user` / `ml-admin` / ロールなし / 削除予定・削除済み）
- `render(result) -> DiscordMessage` のスナップショット
- Discord / Proxmox / HTTP install / SMB / Tailscale / Prometheus アダプタ契約

### 書かない

- import 可能性や定数リテラルの追試
- getter / setter の往復だけを見るテスト
- 標準ライブラリや外部ライブラリ自身の動作追試
- 例外メッセージの完全一致
- 内部 private 関数をモックして戻り値を追試するテスト
- 設定ファイル・Dockerfile・`compose.*.yaml`・`justfile`・シェルスクリプト・YAML の文言やキーをそのまま追試する静的ミラー / grep テスト（変更検出器）
- 外部 OS・CLI ツール（Proxmox ホストの `qm`/`zpool`/`apt`、`install.sh` 周辺の `systemctl`/`restic`/`mountpoint` 等）の挙動をテスト内で勝手に仮定・シミュレートし、その自作出力を検証するテスト
- コア層で検証済みの全ユースケースをアダプタ（Discord / CLI）越しにそのまま再演する重複テスト

## モック方針

- 外部 I/O は `mlgate_core` が定義する差し替え口に対する**軽量な偽物（Fake）**で置き換える（インメモリ・呼び出し記録付き）。ただし Fake 側にプロダクション相当のロジック（通知フォールバック生成など）を再実装してそれを検証する循環テストを書かない
- 内部の private 関数や `sqlite3` 自体はモックしない（SQLite は一時ファイルまたは `:memory:` の実 SQLite を使う）。実バイナリがローカルで決定的に実行できる場合（例: `ssh-keygen`）もモックせず実バイナリで検証する

## 関連

- 設計境界：skill `architecture-boundaries`
- 規約：skill `refactor-conventions`
