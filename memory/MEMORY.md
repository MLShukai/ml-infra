# MEMORY

このプロジェクトのメモリ索引。1 メモリ 1 ファイル、ここには 1 行のリンクだけを置く。詳細は各ファイルへ。

エージェント固有のメモリ・中間メモは [agents/](agents/) 配下にある。

## user

- [ユーザー像](user_role.md) — 日本語でやり取り。`ml-infra` の開発者。Gemini/初期設定の参考リポジトリは `Geson-anko/mujou`

## project

- [プロジェクトの目的](project_purpose.md) — 共用 GPU クラスタ（Proxmox VE）から Discord で独立 VM を確保・停止・複製・破棄するインフラソフトウェア
- [ソフトウェア構成と設計境界](project_architecture.md) — `mlgate_core` は外部 I/O 非依存、`Hypervisor`（Proxmox API）等の差し替え口分離、ゲスト外での境界防御
- [仕様書（specs/）の索引](project_specs_overview.md) — `specs/` 配下の各仕様書ファイルと担当範囲の一覧

## feedback

- [文書の言語](feedback_doc_language.md) — `specs/`・計画書・`AGENTS.md`・skill・`memory/` は日本語、docstring とコメントは英語、コミットと PR タイトルは英語の規約形式
- [質問は最後にまとめる](feedback_questions_at_end.md) — 確認事項は推奨案で進め、質問は報告の最後に一覧で出す（破壊的操作・`main` 直接変更・本番適用は事前確認）
- [良いセンスのコード](feedback_good_taste.md) — 特別扱いはデータ構造の見直しで消す、短い関数、浅いネスト、使用者のいない抽象化を作らない
- [ガードは提供シナリオの中だけ](feedback_guards_within_scenarios.md) — 入力検証・状態の検査は境界で起こりうる誤りに止め、重複する防御コードは書かない
- [0.x の間は互換を残さない](feedback_no_compat_in_0x.md) — 0.x の破壊的変更に互換シムを残さず `CHANGELOG.md` に書く
- [本質的で実質的なテストに絞る](feedback_substantive_tests.md) — 外部動作を仮定する偽 OS/モック追試や静的ファイルの文言ミラーを排除し、実 SQLite・実バイナリ・純粋ロジック・境界契約を検証する
- [マージ済みブランチは原則削除する](feedback_delete_merged_branches.md) — PR マージ後はリモート・ローカルブランチおよび紐づく worktree を削除し `git fetch --prune origin`、クリーンな `main` 上なら `git pull --ff-only` で最新化する
