---
name: feedback-no-compat-in-0x
description: 0.x の間は破壊的変更に不要な互換シムを残さず単に消し、CHANGELOG に書く（agent/ の state.json 後方互換のみ例外）
metadata:
  type: feedback
---

0.x の間は、内部 API や CLI 構成を変更するときに古い名前の互換シムや deprecation 警告を残さず単に消し、`CHANGELOG.md` の `## [Unreleased]` に記録する。

**例外:** `ml-gates` の自動更新およびローリング配布の途中で新旧が混在しても壊れないよう、マシン側 `agent/` が古い形式の `/etc/mlgate/state.json` を読める後方互換だけは仕様どおり維持する（[[project-architecture]]）。
