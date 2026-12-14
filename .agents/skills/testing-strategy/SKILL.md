---
name: testing-strategy
description: ml-infra のテスト戦略。3 段階テスト（単体・結合・実機）、外部 I/O の差し替え（Clock / 一時 SQLite / 偽アダプタ）、render スナップショット・Discord 契約テスト、決定性の維持、tests/ レイアウト、マーカー規約。テストを書く・壊れたテストを調査する前に読む。
---

# ml-infra テスト方針

## 3 段階の検証

1. **単体・契約テスト（`just test` / PR の CI）**：コアのユースケース・状態遷移・検証・権限、`agent/` の純粋ロジック、`render` のスナップショット、Discord アダプタの契約テスト、hook と import 層の検査。Discord や実マシンなしで数秒で完了する
2. **結合試験（`@pytest.mark.e2e` / Proxmox VE 上の VM 群）**：`mlgatectl`（CLI アダプタ）経由で `t-gates`・`t-ml-*`・`t-nas` 上の `mlgate`・sshd・systemd cgroup・Docker・NFS・Prometheus/Alertmanager・restic を検証する
3. **実機確認**：本物の GPU マシン 1 台での NVIDIA/AMD ドライバ・GPU コンテナ・リモートデスクトップ確認

## 基本原則

- **公開インターフェースと観測可能な振る舞いをテストする**：内部実装の詳細や private 関数（`_` prefix）を直接テストしない
- **決定性**：壁時計 (`datetime.now()` / `time.time()`) や実ネットワークに依存しない。進められる `Clock`、一時 SQLite、偽の `MachineAgent` / `Tailscale` / `Metrics` / `Notifier` を注入して再現可能にする
- **本番隔離**：テストコードに本番 IP（`192.168.200.*`）や実トークンを書かない
- **冪等性の検証**：`mlgate` サブコマンドや受け入れ処理は、同じ入力を 2 回実行しても壊れないこと・同じ結果になることを確かめる
- **クラス集約**：テストは `class TestXxx:` にまとめる。テスト関数に戻り値の型アノテーションは不要
- **複数パラメータ**：`@pytest.mark.parametrize` を使う
- **例外検証**：メッセージは substring で検証する（`assert "expected" in str(exc.value)`）

## テストレイアウト

`tests/` は `src/` と `agent/` の構成に対応する。

```
src/mlgate_core/<module>.py      ↔ tests/mlgate_core/test_<module>.py
src/mlgate_adapters/<pkg>/...    ↔ tests/mlgate_adapters/<pkg>/test_...
agent/<module>.py                ↔ tests/agent/test_<module>.py
```

横断的な検査ファイル：

- `tests/test_layers.py`：AST 解析で `mlgate_core` の外部 I/O 非依存と `agent/` の標準ライブラリ限定・`shell=True` 禁止を検査する
- `tests/test_agent_hooks.py`：`.agents/hooks/` の振る舞いを検証する

## マーカー

- `--strict-markers` が有効。新しいマーカーは `pyproject.toml` の `[tool.pytest.ini_options].markers` に登録してから使う
- `slow`：時間のかかるテスト。`just test-fast` で除外、`just test` / `just run` で実行
- `e2e`：Proxmox VM 環境が必要な結合試験。通常の単体テストと分離する

## 何をテストするか / しないか

### 書く

- 状態遷移（空き / 占有中 / 予約 / 明け渡し / 期限切れ / 残りプロセス停止 / メンテナンス / 削除予定 → 復元 → 実行）
- 入力検証（ユーザー名、SSH 公開鍵、期間パース、パッケージ名、タグ・対象セレクタ展開）
- 権限判定（`ml-user` / `ml-admin` / ロールなし / 削除予定・削除済み）
- スコープ解決（マシン名 → タグ → 全体 → 既定値、タグ競合の拒否）
- cgroup 文字列からのプロセス・コンテナ持ち主判定
- `render(result) -> DiscordMessage` のスナップショット
- Discord アダプタ契約（偽インタラクション → 正しいユースケースと引数）
- `agent/` の状態ファイル読み書き・破損時フォールバック・旧形式 `state.json` の後方互換

### 書かない

- import 可能性や定数リテラルの追試
- getter / setter の往復だけを見るテスト
- 標準ライブラリや外部ライブラリ自身の動作追試
- 例外メッセージの完全一致
- 内部 private 関数をモックして戻り値を追試するテスト

## モック方針

- 外部 I/O は `mlgate_core` が定義する差し替え口に対する**軽量な偽物（Fake）**で置き換える（インメモリ・呼び出し記録付き）
- 内部の private 関数や `sqlite3` 自体はモックしない（SQLite は一時ファイルまたは `:memory:` の実 SQLite を使う）
- 外部コマンド実行を伴う `agent/` の純粋ロジックは、コマンド実行口を差し替えて検証する

## 関連

- 設計境界：skill `architecture-boundaries`
- 規約：skill `refactor-conventions`
