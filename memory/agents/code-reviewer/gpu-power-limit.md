# GPU 電力制限 & `raw` イメージ廃止 再レビュー

## verdict: approve

前回の must-fix 5 件・should-fix 6 件・nit 2 件の修正をすべて確認し、マージを阻害する問題は解消されています。以下、再レビューで気づいた軽微な 2 点のみ報告します（採否はお任せします）。

## must-fix
なし

## should-fix

1. **AMD テストの `PATH` に `/usr/bin` が含まれており、`nvidia-smi` 導入済み環境で実バイナリを誤検出する**
   - **対象**: `tests/provision/test_node_onboard.py:1363`
   - **問題**: `amd_env["PATH"] = f"{amd_bin}:/usr/bin:/bin"` のため、テスト実行ホストに `/usr/bin/nvidia-smi` が存在する環境（GPU ワークステーション等）では、`mlgate-gpu-power-limit.sh` が先頭の `shutil.which("nvidia-smi")` でホストの実 `nvidia-smi` を拾ってしまい、偽 `rocm-smi` パスを通らずテストが失敗または実機依存になる。`amd_bin` に `python3` のシンボリックリンクだけを置いて `PATH=str(amd_bin)` に絞ると完全に環境非依存になる。
   - **根拠**: `testing-strategy`（決定性・実ハードウェア非依存）。
   - **確信度**: 高

## nit

- `src/mlgate_core/usecases/periodic.py:90-112`: `_validate_power_limit_result` の引数 `check_res_gpus` が `tuple[object, ...]` ＋ `getattr(...)` になっているが、`tuple[GpuPowerLimitEntry, ...]` に型付けすれば `getattr` と `isinstance` の実行時チェックを省けて pyright strict と整合する。

## 検証結果
- `just run`: pass（pre-commit 全項目 Passed / pytest 513 passed, 10 skipped / pyright 0 errors, 0 warnings）
