---
name: feedback-doc-language
description: 文書の言語。仕様書（specs/）・計画書・AGENTS.md・skill・memory は日本語、docstring とコメントは英語、コミットと PR タイトルは英語の規約形式
metadata:
  type: feedback
---

仕様書（`specs/`）・計画書・`AGENTS.md`・skill・agent 定義・`memory/` は日本語で書く。docstring とコードのコメントは英語に統一する。コミットメッセージと PR タイトルは `<種別>(<スコープ>): <内容>` の英語形式。

**Why:** ユーザーとのやり取りが日本語で、参考リポジトリ（`Geson-anko/mujou`）も同じ方針。コードベース内の docstring・コメントを英語に揃えることで言語の混在を防ぐ。

**How to apply:** 新しく書く docstring とコメントは英語にする。日本語の docstring やコメントを見つけたら、そのファイルを触るときに英語に直す。日本語を使うのはユーザー応答、`specs/`、計画書、`AGENTS.md`、`.agents/`、`memory/`。
