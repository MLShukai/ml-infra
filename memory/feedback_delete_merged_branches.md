---
name: feedback-delete-merged-branches
description: マージ完了したブランチ（リモート・ローカルおよび紐づく worktree）は原則削除する
metadata:
  type: feedback
---

PR を `main` へマージ完了したら、その作業ブランチ（リモート・ローカル）および紐づく `.agents/worktrees/<slug>` は残さず削除する。

**Why:** マージ済みブランチや一時 worktree を残すとリポジトリ・ワークツリー一覧が散らかり、進行中ブランチと完了済みブランチの判別が難しくなるため。

**How to apply:** ユーザーからマージまで指示された場合は CI 通過後にマージし、リモート・ローカルの作業ブランチおよび紐づく worktree（`git worktree remove` の後に `git branch -d`）を削除して `git fetch --prune origin` する。さらにルートリポジトリがクリーンな `main` 上にある場合は `git pull --ff-only origin main` でローカル `main` も最新化する（進行中の別ブランチや未コミット変更がある場合は切り替えない）。なお未マージのブランチ・worktree は勝手に削除しない。
