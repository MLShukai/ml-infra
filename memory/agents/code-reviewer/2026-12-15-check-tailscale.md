# Tailscale 疎通確認 (`check-tailscale`)・`.env` フォールバック・本番 `tailnet` 更新 レビュー

## verdict: approve

初回レビューの `must-fix`（2 件）・`should-fix`（3 件）・`nit`（2 件）がすべて解消されていることを確認した（`/home/gop/ml-infra/.env` は一切読み取っていない）。

## must-fix

なし

## should-fix

1. **`src/mlgate_adapters/config.py:186-204`, `246-262` / `tests/mlgate_adapters/test_config.py:176-245`**
   - **問題**:
     1. `_load_dotenv_fallback` に `using_default_config_dir` 条件とテスト専用の公開引数 `dotenv_path` が追加されており、CLI で `--config-dir` を明示指定した場合にカレントディレクトリ等の `.env` が読まれなくなる特別扱い分岐が入っている（`load_settings` の `dotenv_path` はテスト以外に使用者がいない）。
     2. `tests/mlgate_adapters/test_config.py:200` で `monkeypatch.setattr(config_mod, "_default_config_dir", ...)` により `config.py` の内部 private 関数を直接モックしている。`test_cli_check_config_succeeds_for_dev`（L176）に `environ={}` を渡し、`test_real_subprocess_check_config_and_prod_as_rejection` の `--config-dir` に一時ディレクトリ上の TOML を使えば、`dotenv_path` 引数・`using_default_config_dir` 分岐・private 関数モックのいずれも不要にできる。
   - **根拠**: skill `refactor-conventions`（「特別扱いの `if` を減らす」「使用者のいない引数を足さない」）、skill `testing-strategy`（「内部の private 関数をモックしない」）。動作自体は正しくマージ阻害ではないため `code-simplifier` または orchestrator 裁定向けの構造改善指摘とする。
   - **深刻度**: 低 / **確信度**: 高

## nit

なし

## 検証結果
- just run: pass（`compose.dev.yaml` コンテナ内で実行: `pre-commit` 全フック通過、`pytest` 516 passed / 16 skipped、`pyright` 0 errors / 0 warnings）
