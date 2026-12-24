# fix-proxmox-qga-file-write-utf8

## 段階 1: 計画

### 事象と原因

- `/request` 実行時の `HttpxProxmoxHypervisor.configure_guest` で以下のエラーが発生し失敗した:
  `Proxmox API POST /nodes/pve-3070/qemu/100/agent/file-write failed (500): {"message":"Wide character in subroutine entry at /usr/share/perl5/PVE/API2/Qemu/Agent.pm line 660.\n","data":null}`
- 根拠（Proxmox VE `qemu-server` の `src/PVE/API2/Qemu/Agent.pm`）:
  - `file-write` API は `content` に `maxLength => 60 * 1024`、`encode` に boolean（既定 `1`）を受け取る。
  - `($param->{encode} // 1) ? encode_base64($param->{content}) : $param->{content}` を実行し、その結果を QGA `file-write` の `buf-b64` に渡す。
  - PR #32（`vm-home-guide`）で `mlgate-guest-init.sh` に日本語ガイド文面（UTF-8 非 ASCII 文字）が入った結果、Proxmox の JSON パーサがデコードした wide character 文字列を Perl の `MIME::Base64::encode_base64` に渡す経路で 500 エラーとなった。

### 設計・変更範囲

- 公開インターフェース（`Hypervisor` Protocol・`HttpxProxmoxHypervisor.configure_guest`）の変更なし。
- `src/mlgate_adapters/proxmox/client.py`:
  - `HttpxProxmoxHypervisor._qga_write_file` で `content.encode("utf-8")` を `base64.b64encode(...).decode("ascii")` に事前エンコードし、`{"file": file_path, "content": encoded, "encode": 0}` として `POST /nodes/{node}/qemu/{vmid}/agent/file-write` に送信する。
  - `mlgate_core/` への変更はなし（設計境界違反なし）。
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`:
  - `configure_guest` 契約テストで `POST /agent/file-write` の `encode == 0`、`content` が ASCII Base64 であること、デコード結果が `load_guest_init_script()` と一致することを検証する。
- `tests/provision/test_node_onboard.py`:
  - `test_guest_init_script_fits_proxmox_qga_file_write_limit` を Base64 エンコード後の `content` 長（`<= 60 * 1024`）基準に更新する（`encode=0` 時の Proxmox API `maxLength` 制約に合わせる）。
- ドキュメント:
  - `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。
  - `specs/03_vm_templates.md` に `encode=1` 前提の記載がないことは確認済み（変更不要）。

### リスクと確認事項

- `mlgate-guest-init.sh` の Base64 エンコード後サイズは現在 15,860 bytes（上限 61,440 bytes の約 25%）で十分な余裕がある。
- `encode: 0` は既存 `client.py` の Proxmox boolean パラメータ規約（`"full": 0`, `"enable": 1` 等）と一致する。
- 確認事項・解釈の分岐なし。

## 段階 2: テスト実装

- `tests/mlgate_adapters/proxmox/test_proxmox_client.py`: `configure_guest` 契約テストを `encode=0` かつ `base64.b64encode(load_guest_init_script().encode("utf-8")).decode("ascii")` に更新し、実装前に Red を確認。
- `tests/provision/test_node_onboard.py`: `test_guest_init_script_fits_proxmox_qga_file_write_limit` を Base64 エンコード後のサイズ上限（`<= 60 * 1024`）検査に更新。

## 段階 3: 機能実装

- `src/mlgate_adapters/proxmox/client.py`: `_qga_write_file` で UTF-8 バイト列を事前 Base64 エンコードして `encode: 0` で送信するよう変更。
- `just run`（pre-commit / pytest 461 passed / pyright 0 errors）通過。

## 段階 4: リファクタリング・自己レビュー

- `git diff` を通しで確認し、設計境界・公開 IF 不変・要求からのトレース可能性を確認。
- `tests/mlgate_adapters/proxmox/test_proxmox_client.py` の `expected_b64` 厳密比較と重複していた `isascii()` / `b64decode()` 追試 3 行を削除。

## 段階 5: ドキュメント

- `CHANGELOG.md` の `## [Unreleased]` / `### Fixed` に追記。
- `specs/03_vm_templates.md`・`README.md`・`AGENTS.md` に同期対象がないことを確認。
