---
name: feedback-no-compat-in-0x
description: 0.x の間は破壊的変更に不要な互換シムを残さず単に消し、CHANGELOG に書く
metadata:
  type: feedback
---

0.x の間は、内部 API・CLI・設定キー・命名（例: `ml-gates` → `ml-gate`、`ML_GATE_ENV`）を変更するときに古い名前の互換シムや deprecation 警告を残さず単に消し、`CHANGELOG.md` の `## [Unreleased]` に記録する（[[project-architecture]]）。
