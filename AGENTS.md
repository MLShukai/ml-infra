# AGENTS.md

Google Antigravity（Gemini）がこのリポジトリを扱う際の常駐ルール。詳細な手順は `.agents/skills/`、設計判断と経緯の正本は [memory/MEMORY.md](memory/MEMORY.md) に置き、ここには常に守るべき判断基準と不変条件だけを書く。

## 応答と言語

- **ユーザー応答・仕様書（`specs/`）・計画書・skill・`memory/`**：日本語で書く
- **コード・コマンド・パス・識別子・ログ引用**：原語のまま残す
- **コミットメッセージ・PR タイトル**：英語の規約形式 `<種別>(<スコープ>): <内容>`
- **docstring・コードコメント**：英語で統一する

## プロジェクト概要

`ml-infra` は共用 ML マシン群を安全かつ自律的に運用するためのインフラソフトウェアおよび構成管理リポジトリ。

- **コントロールプレーン（`ml-gates`）**：Discord Bot・CLI アダプタ（`mlgatectl`）・定期処理・SQLite レジストリ・Prometheus/Alertmanager 連携を担う。コア（`src/mlgate_core/`）とアダプタ（`src/mlgate_adapters/`）を分離する
- **マシン側エージェント（`agent/`）**：各 ML マシンに配置する `mlgate` CLI と `mlgate-keys`（sshd `AuthorizedKeysCommand`）。占有状態の正本はマシン側（`/etc/mlgate/state.json`）に置き、`ml-gates` 停止中もログイン制御・期限切れ・明け渡しが単独で動き続ける
- **構成管理・監視・試験環境**：マシン定義（`machines.yaml`）、基本パッケージ（`packages/base.yaml`）、アラートルール（`alerts/`）、pyinfra 構成管理（`provision/`）、Proxmox VE 上の結合試験環境（`e2e/`）
- **設計仕様**：`specs/` にまとまっている（ファイル名と中身の対応は [memory/project_specs_overview.md](memory/project_specs_overview.md) を参照）

## 開発原則

慎重さを速度に優先する。確認事項は推奨案で進め、質問は作業の区切りにまとめて提示する（[memory/feedback_questions_at_end.md](memory/feedback_questions_at_end.md)）。ただし破壊的操作・`main` への直接変更・本番環境への適用は事前に確認する。

1. **実装前に根拠を確かめる**：推測でコードや仕様を補完しない。対象コード・`specs/`・`memory/MEMORY.md` を読んでから着手し、解釈が分かれる点とトレードオフを明示する
2. **最小限・シンプルに保つ**：要求されていない機能・柔軟性・将来のための抽象化を足さない。起こり得ない内部状態の防御コードを書かない（0.x の間は不要な互換シムを残さず消す。例外は自動更新中の `agent/` の `state.json` 後方互換のみ）
3. **diff を要求範囲に絞る**：周辺コードをついでに整形・リファクタしない。片付けるのは自分の変更で生じた未使用コードだけ。diff の全行をユーザー要求にトレースできる状態を保つ
4. **ゴール駆動で検証する**：検証可能な成功条件を先に置き、`just run` が通るまで修正と検証を繰り返す

## 不変の原則

### コアとアダプタの分離・マシン側エージェントの独立性

`ml-infra` の信頼性とテスト容易性の基盤。破る必要がある場合は必ずユーザーに確認し、理由を `memory/` に残す。

- **コアの独立性**：`src/mlgate_core/` は `discord`・`asyncssh`・`httpx`・`sqlite3`・`pyinfra`・`mlgate_adapters` を import しない。外部 I/O（Registry / MachineAgent / Tailscale / Metrics / Notifier / Clock / GitSource）はすべて差し替え口経由で注入する
- **表示の純粋関数化**：コアの結果を Discord メッセージへ変換する処理は純粋関数（`render(result) -> DiscordMessage`）とし、Discord なしでスナップショットテストできるようにする
- **マシン側 `agent/` は標準ライブラリのみ**：`agent/` 配下は Python 標準ライブラリ以外のサードパーティ依存を持たない。`mlgate` の全サブコマンドは冪等・JSON 出力・`flock` 排他とし、外部コマンドは配列渡し（`shell=True` 禁止）にする
- **秘密情報と本番隔離**：トークン・OAuth 認証情報・パスワード・SSH 秘密鍵は git にも設定ファイルにも書かず環境変数のみ。開発・テストから本番セグメント（`192.168.200.0/24`）・本番 Discord・本番 Tailnet・本番 NAS に触れない
- **詳細**：skill `architecture-boundaries` を参照。違反疑いはフック（`posttooluse-boundary-guard.py`）と `tests/test_layers.py` が検出する

### テスト・ドキュメント・カプセル化

- **テスト**：外部 I/O は差し替え口（偽物・進められる `Clock`・一時 SQLite）で決定的に検証し、本番リソースや実 Discord に依存しない。`class TestXxx` 集約、`tests/` は `src/`・`agent/` の構造に対応する（skill `testing-strategy`）
- **ドキュメント**：`specs/` は設計仕様（日本語）、`README.md` / `CONTRIBUTING.md` は運用・開発ガイド、docstring とコメントは英語
- **カプセル化**：内部実装と `__init__` 属性は原則 `_` prefix。外部から必要な名前だけ公開する（skill `refactor-conventions`）

## アーキテクチャとツーリング

- **パッケージ管理**：`uv`（`uv.lock` をコミット）。**`pip install` は禁止**（hook がブロック）。依存追加は `uv add` / `uv add --dev`
- **Python**：3.12 以上（`.python-version` は `3.12`）。CI で 3.12 / 3.13 を検証
- **品質ツール**：`just`、`pyright`（`src/` と `agent/` は strict、他は standard）、`ruff`（line-length 88）、`pre-commit`（ruff / pyupgrade / mdformat / codespell / uv-lock / pygrep-hooks）
- **設定**：`ML_GATES_ENV`（`dev` / `test` / `prod`）で `config/<env>.toml` を読み込み、`pydantic-settings` で起動時検証。秘密情報は環境変数（`.env` / `/etc/ml-gates/env`）のみ

## コマンド

| レシピ           | 内容                                                            |
| ---------------- | --------------------------------------------------------------- |
| `just setup`     | 開発環境セットアップ（`uv venv` + `uv sync` + pre-commit 導入） |
| `just format`    | pre-commit フックを全ファイルに実行                             |
| `just test`      | pytest（coverage 付き）                                         |
| `just test-fast` | `slow`・`e2e` を除いた pytest（反復用）                         |
| `just type`      | `pyright`（`src/`・`agent/` は strict、他は standard）          |
| `just run`       | format → test → type。**コミット前の必須ゲート**                |
| `just clean`     | 生成物・キャッシュの削除                                        |

単一テスト: `uv run pytest tests/test_agent_hooks.py -v` / 絞り込み: `uv run pytest -k "<expr>"`

## Git 運用

- **ブランチ**：`main` から `<種別>/<日付>/<内容>` で分岐（種別: `feature`, `fix`, `refactor`, `docs`, `chore`）。`main` へ直接 commit せず、merge はユーザー判断（初期設定など明示指示があるときのみ例外）
- **コミット**：`<種別>(<スコープ>): <内容>`、1 commit 1 関心事。`just run` 通過前に commit しない
- **禁止**：force push、`git reset --hard`、`--no-verify`、未確認の破壊的操作
- **変更履歴**：利用者・運用者に見える変更は `CHANGELOG.md` の `## [Unreleased]` に追記

## エージェント運用（Antigravity / Gemini）

- **既定はシングルエージェント**：明示指定がない限り skill `solo-dev-cycle` で 計画 → テスト → 実装 → リファクタ → ドキュメント を自分で回す
- **複数エージェントの使い分け**：
  - ユーザーが「エージェントチームで」「並列で」と明示したときだけ skill `agent-team-startup` に従い `orchestrator` 役を担う
  - 独立ファイル群への同時編集には `invoke_subagent(..., Workspace="share")` を使い、複数モジュールのファンアウト監査には `run_workflow` を活用する
- **カスタムサブエージェント（`.agents/agents/`）**：`implementation-planner` →（任意 `spec-test-author`）→ `plan-implementer` → `code-reviewer` ⇄ `code-simplifier`
- **モデル階層の指定（`invoke_subagent` の `Model`）**：
  - 計画・レビュー・事実検査：既定の `inherit`（重い設計判断は `pro`）
  - 仕様確定後の実装・定型テスト：`flash` または `inherit`
- **進捗・計画・コンテキスト**：複数ステップの作業は `update_steps` で進捗を可視化し、設計計画・レポートは Artifact または `memory/agents/<agent-name>/<task-slug>.md` に残す。長い会話の整理は標準の `/compact` を使う
- **ユーザーへの質問**：メインエージェントだけが `ask_question` 等で直接質問する。サブエージェントの確認事項は報告に含めてメインが中継する

## Hooks（`.agents/hooks.json`）

| hook                            | 発火タイミング                                               | 役割                                                                               |
| ------------------------------- | ------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| `pretooluse-guard-command.py`   | `PreToolUse`（`run_command`）                                | `pip install` 系と `git commit --no-verify` をブロック                             |
| `posttooluse-boundary-guard.py` | `PostToolUse`（`edit_file` / `write_file`）→ `PreInvocation` | `mlgate_core` の外部 I/O 混入、`agent/` の非標準依存・`shell=True` を 1 回警告する |

純 Python（標準ライブラリのみ）・fail-open。テストは `tests/test_agent_hooks.py`。

## メモリ参照

プロジェクト固有の規約・知見・好み・未決定事項は [memory/](memory/)（git 管理）に保存する。セッション開始時、または規約に関係する作業の前に [memory/MEMORY.md](memory/MEMORY.md) を確認し、新しい決定やフィードバックは 1 メモリ 1 ファイルで追加して `MEMORY.md` から 1 行リンクを張る。

## 索引（skill）

- 設計境界: `architecture-boundaries`
- 開発フロー: `solo-dev-cycle`（既定）/ `agent-team-startup`（明示時）/ `maximize-parallels`
- 規約: `testing-strategy` / `refactor-conventions`
- Git: `github-pr` / `merge-main` / `do-on-worktree`
- 日本語の推敲: `yomiyasu` / 言語切替: `japanese`
