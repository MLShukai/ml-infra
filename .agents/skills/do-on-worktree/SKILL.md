---
name: do-on-worktree
description: 進行中の別タスクを止めずに、main から分岐した worktree で新しいタスクを裏で並行して進める手順。現在のブランチで別作業が進行中なのに独立した変更を依頼されたとき、「worktree で」「裏で進めて」と言われたときに参照する。
---

# 別タスク進行中に worktree で裏作業を進める

現在のブランチで別タスクが進行中のまま、それとは独立した変更を `main` から分岐して並行で進めるための手順。進行中の作業には一切手を加えず、新しいブランチと worktree で実装する。この手順は PR を出すところまでを扱う。

関連: skill [github-pr](../github-pr/SKILL.md)。

## いつ使うか

- 現在のブランチで別タスクが進行中（未コミット変更やレビュー待ちのコミットがある）
- それとは無関係・独立した変更を新たに依頼された
- ユーザーが「worktree で」「裏で進めて」と明示した

進行中タスクの続きや関連する変更なら、worktree に分けず同じブランチで続ける。判断に迷ったら独立性をユーザーに確認する。

## 手順

### 1. 状況確認

```bash
git branch --show-current   # 進行中タスクのブランチ
git status --short          # 進行中の未コミット変更
```

進行中タスクと今回の依頼が本当に独立しているか確認する。関連していれば worktree にせず同ブランチで続ける。

### 2. worktree を作る

`git worktree add` で `origin/main`（または最新の `main`）から分岐した worktree を `.agents/worktrees/<slug>/` に作る。

```bash
git fetch origin main
git worktree add -b <種別>/<日付>/<内容> .agents/worktrees/<slug> origin/main
```

- ブランチ名は [AGENTS.md](../../../AGENTS.md) の `<種別>/<日付>/<内容>` 形式に従う
- 進行中ブランチの変更は持ち込まれず、進行中タスクのファイルには触れない
- 独立したサブエージェントに丸ごと任せたい場合は、`invoke_subagent` の `Workspace: "share"` で共有リポジトリの独立ワークスペースを使うこともできる

### 3. 作業する

依頼された変更を worktree 内で実装する。`AGENTS.md` の開発原則・Git 運用に従う。
`run_command` は呼び出しごとに新しいセッションで動くため、git 操作は `git -C .agents/worktrees/<slug> ...` で対象を明示し、他の worktree のブランチを切り替えない。

### 4. 検証

変更内容に応じて検証する（コード変更なら worktree 内で `just run`）。**検証通過前にはコミットしない**。

### 5. コミット

`AGENTS.md` のコミット規約（`<種別>(<スコープ>): <内容>`、1 コミット 1 関心事）に従う。

### 6. PR を出す

skill [github-pr](../github-pr/SKILL.md) の手順で worktree のブランチを push し、`main` への PR を作成する。

### 7. 後始末

- **PR 作成までで終える場合（既定）**：worktree とブランチはディスクに残し、マージや削除はユーザー判断に任せる（未マージの worktree に対する `git worktree remove` は明示指示なしに実行しない）。
- **ユーザーからマージまで明示指示され、PR マージが完了した場合**：マージ済みブランチを残さない方針に従い、worktree とローカル・リモートブランチを削除して `git fetch --prune origin` で整理する。ルートリポジトリがクリーンな `main` 上にある場合は `git pull --ff-only origin main` でローカル `main` も最新化する（進行中の別ブランチや未コミット変更がある場合は切り替えない）。

```bash
git worktree remove .agents/worktrees/<slug>
git branch -d <ブランチ名>
git push origin --delete <ブランチ名> 2>/dev/null || true
git fetch --prune origin
# ルートがクリーンな main 上の場合のみ
git pull --ff-only origin main
```

## 注意点

- 進行中タスクのブランチには絶対に commit しない
- `main` へ直接 commit / merge しない（`AGENTS.md` の Git 運用）。マージはユーザーから明示指示があるときのみ行う
- worktree は `.agents/worktrees/<slug>/` に作られ、元タスクのファイルとは別物
