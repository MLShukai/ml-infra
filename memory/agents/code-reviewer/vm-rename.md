# `/rename`（VM 名称変更）再レビュー

## verdict: approve

## must-fix
なし（初回指摘の DB 更新失敗時ロールバックおよびノード欠落時 `StateError` 検証はすべて解消され、`rename_vm` の行カバレッジは 100%）

## should-fix
なし（境界値 parametrize・他ユーザー VM 衝突テスト、および `CHANGELOG.md` / `docs/` / `specs/` 更新はいずれも反映済み）

## nit
なし（監査イベント記録順、CLI `mutation_lock` 検証、Proxmox `{"data": null}` 同期応答テストもすべて対応済み）

## 検証結果
- `just run`（worktree `/home/gop/ml-infra/.agents/worktrees/vm-rename`）: pass（pre-commit 全フック通過、pytest 519 passed / 10 skipped、pyright 0 errors）
- `uv run pytest tests/mlgate_core/test_vms.py -k TestRenameVm --cov=mlgate_core.usecases.vms --cov-report=term-missing`: pass（`rename_vm` 行 1231–1292 は Missing 0 / カバレッジ 100%）
