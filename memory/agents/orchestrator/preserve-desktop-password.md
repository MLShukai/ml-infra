# preserve-desktop-password 開発記録

## 段階 1: 計画

### 背景・目的
- 現行実装では `Hypervisor.setup_desktop` が呼ばれるたびに `ProxmoxClient` が毎回新しい一時パスワードを生成し、`mlgate-desktop-init` が `grdctl rdp set-credentials` と `sunshine --creds` を無条件で上書きしていた。
- そのため `desktop` VM を停止・再開（`/start` や起動予約からの起動）するたびに RDP / Sunshine のパスワードが変わってしまう問題があった。
- 今後は **VM 作成時（初回起動）のみ初期パスワードを設定**し、既存 VM の起動・再起動時は **VM のパスワードを変更しない** 方針へ改める（パスワード忘れ等の明示的な再発行は `/desktop <vm>` を維持する）。

### 公開インターフェース・契約
1. `src/mlgate_core/ports.py`:
   - `Hypervisor.setup_desktop(..., display_gpu_index: int | None = None, reset_password: bool = False) -> DesktopCredentials`
   - 既定値を `reset_password=False` とし、「既定ではパスワードを変更しない」不変条件を型・シグネチャに組み込む。
2. `src/mlgate_adapters/proxmox/client.py`:
   - `ProxmoxClient.setup_desktop(..., display_gpu_index: int | None = None, reset_password: bool = False) -> DesktopCredentials`
   - `reset_password=True` のときのみ `secrets.token_urlsafe(16)` を生成して JSON stdin に `"password"` を含め、`DesktopCredentials(username=..., ip=..., password=password)` を返す。
   - `reset_password=False` のときは JSON stdin に `"password"` を含めず、`DesktopCredentials(username=..., ip=..., password="")` を返す。
3. `provision/node_onboard/mlgate-desktop-init.sh`:
   - JSON stdin の `password` を省略可（`None` 許容）とする。指定された場合のみ 8 文字以上の文字列であることを検証する。
   - `PASSWORD` が非空のときのみ `grdctl rdp set-credentials` と `sunshine --creds` を実行する。空のときは display GPU ポリシー・virtual display・GDM・TLS・`sunshine.conf`・サービス再起動・ポート検証のみを行い、既存の RDP / Sunshine 認証情報を保持する。
4. `src/mlgate_core/usecases/vms.py`:
   - `request_vm`（即時作成）: `setup_desktop(..., reset_password=True)`。初回パスワードを DM 送信（DM 不可時は ephemeral 救済）。
   - `dispatch_queue` (`action.kind == "create"`): `setup_desktop(..., reset_password=True)`。初回パスワードを `queued_started` DM に含める。
   - `start_vm`（既存 VM 起動）: `setup_desktop(..., reset_password=False)`。パスワードを変更しないため `desktop_credentials` DM は送らない（`dm_blocked=False`）。`StartVmResult.desktop_credentials` には `password=""` の接続情報を格納する。
   - `dispatch_queue` (`action.kind == "start"`): `setup_desktop(..., reset_password=False)`。`queued_started` DM にはパスワードなし（変更なし案内＋RDP/Sunshine 接続先）を含める。
   - `desktop_control` (`/desktop <vm>`): `setup_desktop(..., reset_password=True)`。明示的にパスワードを再発行し DM 送信。
5. `src/mlgate_core/render.py`:
   - `_format_desktop_creds_block(creds)`: `creds.password` が非空なら `- パスワード: \`...\``、空なら `- パスワード: 変更なし（再発行は \`/desktop <vm>\`）` を出力する。
   - `render_start_vm_reply(result)`: `status == "running"` で `desktop_credentials` がある場合、`password` が空なら（秘密情報を含まないため）ephemeral 返信に接続情報ブロックを表示する。`password` 非空時は従来どおり `dm_blocked=True` の場合のみ表示する。
6. `src/mlgate_adapters/discord/commands.py`:
   - `/desktop` の description を「一時パスワード」から「パスワード」へ整合させる。

### 設計境界・リスク確認
- `src/mlgate_core/` は外部 I/O（`secrets` 含む直接実行ではなく `Hypervisor` 差し替え口経由）への非依存を維持する。
- DM 成功時にパスワード文字列が ephemeral に露出しない不変条件を維持する。
- `/clone` 後の初回 `/start` は複製元 VM のディスク（keyring / Sunshine credentials 含む）を引き継ぐため、パスワード変更なしでそのまま維持しつつ `sunshine.conf` の `csrf_allowed_origins` に新 IP を追記する。

### テスト観点（段階 2）
1. `tests/provision/test_node_onboard.py`:
   - `mlgate-desktop-init.sh` の JSON パースで `password` 省略および `null` を受け入れ `PASS_FILE` が空になること、空文字や 8 文字未満は拒否されること。
   - 偽コマンド環境で `mlgate-desktop-init` 実行時、`password` 省略時は `grdctl rdp set-credentials` と `sunshine --creds` を呼ばずに既存の認証情報を維持し、`password` 指定時のみ両コマンドが呼ばれること。
2. `tests/mlgate_adapters/proxmox/test_proxmox_client.py`:
   - `ProxmoxClient.setup_desktop` の既定（`reset_password=False`）では `input-data` に `password` が含まれず戻り値の `creds.password == ""` であること。
   - `reset_password=True` では 16 文字以上のパスワードが生成され `input-data["password"] == creds.password` であること。
3. `tests/mlgate_core/test_vms.py`:
   - `request_vm` (`desktop`) および `dispatch_queue` (`create`) は `setup_desktop(..., reset_password=True)` を呼び初回パスワード付き DM を送ること。
   - `start_vm` (`desktop`) は `setup_desktop(..., reset_password=False)` を呼び、`desktop_credentials` DM を送らず `dm_blocked=False` かつ `desktop_credentials.password == ""` であること。
   - `dispatch_queue` (`start`, `desktop`) は `setup_desktop(..., reset_password=False)` を呼び、`queued_started` DM にパスワード文字列を含めず「変更なし」案内を含めること。
   - `desktop_control` (`/desktop`) は `setup_desktop(..., reset_password=True)` を呼び、新しいパスワード付き DM を送ること。
4. `tests/mlgate_core/test_render.py`:
   - `_format_desktop_creds_block` 経由で `password` あり／なし（空文字）それぞれの描画（`render_start_vm_reply`, `render_queued_started_dm`, `render_request_vm_reply`, `render_desktop_reply`）を検証。

### 実装・ドキュメントステップ
- 段階 2: `tests/` に上記テストを実装し、対象テストが red になることを確認する。
- 段階 3: `provision/`・`src/` を実装し、`just run` を green にする。
- 段階 4: `git diff origin/main...HEAD` を通読し自己レビュー・リファクタリングする。
- 段階 5: `specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`specs/11_remote_desktop.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md` を同期し、再度 `just run` を確認する。

## 段階 2〜3: テスト・実装メモ
- 4 箇所のテストファイル（`test_vms.py` / `test_render.py` / `test_proxmox_client.py` / `test_node_onboard.py`）に先行テストを書き、すべて期待どおり red になることを確認した。
- その後 `ports.py` / `usecases/vms.py` / `render.py` / `proxmox/client.py` / `discord/commands.py` / `mlgate-desktop-init.sh` を実装し、`just run` が green（629 passed, pyright 0 errors）になることを確認した。

## 段階 4: 自己レビュー・リファクタリング
- `git diff` を通読し、設計境界・秘密情報非露出・境界値（`password=None`/省略/空文字/短文字列）・不要 diff の混入がないことを確認した。
- 改善点: `_format_desktop_creds_block` に `vm_name` を渡すように整理し、パスワード未変更時の案内が `/desktop <vm>` ではなく具体的な `/desktop <vm.name>` を表示して他レンダラー（`/start <vm.name>` 等）と一貫するように改善した。

## 段階 5: ドキュメント同期
- `specs/02_user_management_spec.md`、`specs/05_discord_spec.md`、`specs/11_remote_desktop.md`、`docs/user-guide.md`、`docs/discord-readme.md`、`CHANGELOG.md` を更新し、初回作成時のみパスワード発行・再起動時は維持・明示的再発行は `/desktop <vm>` の仕様へ統一した。
- `origin/main` に先行マージされた `/restart`（PR #76）をマージで取り込み、`restart_vm` / `render_restart_vm_reply` および関連テスト・仕様書も同じパスワード保持仕様へ統合した。
