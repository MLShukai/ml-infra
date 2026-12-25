# Task Record: Fix `just ts-up` UTF-8 Subprocess Decoding on Windows

## 段階 1: 計画

### 事象と原因

- Windows（日本語 CP932 ロケール）で `just ts-up` を実行し、ブラウザで Tailscale ログインを完了した直後に以下でクラッシュする:
  - `UnicodeDecodeError: 'cp932' codec can't decode byte 0x88 in position 10594: illegal multibyte sequence`（`subprocess._readerthread`）
  - 続いて `AttributeError: 'NoneType' object has no attribute 'strip'`（`proxy_ctl.py:114`）
- 原因は `provision/tailscale_proxy/proxy_ctl.py` の `_default_runner` が `subprocess.run(..., capture_output=True, text=True, check=False)` を `encoding` / `errors` 未指定で呼んでいること。
- ログイン完了後の `tailscale status --json` 出力（Docker コンテナ内 Linux からの UTF-8 JSON）に日本語ユーザー名等の非 ASCII UTF-8 バイト列が含まれると、Windows では既定エンコーディング（`cp932`）でのデコードが失敗し、`_readerthread` が例外終了して `CompletedProcess.stdout` が `None` になる。

### 変更方針

- 公開インターフェース（`run_up` / `run_down` / `run_status` / `run_wg_toggle` / `main`）は変更しない。
- `provision/tailscale_proxy/proxy_ctl.py`:
  - `_default_runner` に `encoding="utf-8", errors="replace"` を指定する。コンテナ由来の UTF-8 出力をホストのロケールに依存せずデコードし、万一不正な UTF-8 バイト列が混入しても `_readerthread` が落ちて `stdout`/`stderr` が `None` にならないようにする。
- `tests/provision/test_tailscale_proxy_ctl.py`:
  - 公開関数 `run_up`（デフォルト `runner`）経由で、本物の `subprocess.run` と子プロセスを用いて、CP932 でデコード不能な UTF-8 文字を含む `tailscale status --json` および不正な UTF-8 バイト列を含む stderr でも正常に `ml-infra-wg.conf` を出力できる回帰テストを追加する。
  - `test_run_up_builds_waits_for_login_and_exports_private_wg_config` の POSIX パーミッション検証（`0o600`）は `sys.platform != "win32"` に限定し、Windows 上でも同テストファイル全体が通るようにする。
- `CHANGELOG.md`: `## [Unreleased]` / `### Fixed` に追記する。

### 設計境界・リスク確認

- `src/mlgate_core/` には触れない。外部依存も追加しない（標準ライブラリのみ）。
- `errors="replace"` は正当な UTF-8 出力を変質させず、非 UTF-8 出力時のクラッシュを防ぐ。

## 段階 2〜3: テスト実装・機能実装

- `tests/provision/test_tailscale_proxy_ctl.py` に `test_run_up_default_runner_decodes_utf8_and_invalid_bytes_under_non_utf8_locale` を追加し、実装前にユーザー報告と同一の `UnicodeDecodeError` (`cp932`) → `AttributeError: 'NoneType' object has no attribute 'strip'` (`proxy_ctl.py:114`) で失敗（RED）することを確認。
- 同テストファイルの POSIX パーミッション検証（`0o600`）を `if sys.platform != "win32":` でガードし、Windows でも全テストが実行可能になるように調整。
- `provision/tailscale_proxy/proxy_ctl.py` の `_default_runner` に `encoding="utf-8", errors="replace"` を追加し、`tests/provision/test_tailscale_proxy_ctl.py`・`tests/test_layers.py`・`tests/test_agent_hooks.py`（103 passed）・`ruff`・`pyright --pythonplatform Linux` の通過を確認。

## 段階 4: 自己レビュー

- `git diff` を通しで確認。公開インターフェース不変、`_default_runner` の private 維持、`mlgate_core` 非接触、本番 IP・秘密情報なし、全行が要求にトレース可能。整理点なし。

## 段階 5: ドキュメント

- `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。`README.md` / `docs/` / `specs/` への影響なし。
