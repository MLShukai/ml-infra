---
name: feedback-delete-merged-branches
description: マージ完了したブランチ（リモート・ローカルおよび紐づく worktree）は原則削除する
metadata:
  type: feedback
---

PR を `main` へマージ完了したら、その作業ブランチ（リモート・ローカル）および紐づく `.agents/worktrees/<slug>` は残さず削除する。

**Why:** マージ済みブランチや一時 worktree を残すとリポジトリ・ワークツリー一覧が散らかり、進行中ブランチと完了済みブランチの判別が難しくなるため。

**How to apply:** ユーザーからマージまで指示された場合は CI 通過後に `gh pr merge <番号> --merge --delete-branch` でリモートブランチごとマージし、続けてローカルの worktree（`git worktree remove`）・マージ済みブランチ（`git branch -d`）を削除して `git fetch --prune origin` する。なお未マージのブランチ・worktree は勝手に削除しない。
