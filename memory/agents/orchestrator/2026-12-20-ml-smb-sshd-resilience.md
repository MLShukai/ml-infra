# 2026-12-20: `ml-smb` SSH デーモンの巻き込み kill 耐性・自動復旧・ホスト鍵永続化

## 背景と原因

UGREEN NAS（UGOS Pro）上で稼働する `ml-smb` コンテナ（`192.168.200.3`）において、コンテナ内の `sshd` プロセスが消え SSH 接続不能になる事象が再発した。

- **直接原因**：UGOS Pro のホスト側 SSH 停止／自動無効化処理がプロセス名（`sshd`）ベースで kill を実行し、PID namespace を越えてコンテナ内の `/usr/sbin/sshd` まで巻き込んで終了させていた（ユーザー側で実機確認済み）。
- **構造的要因**：
  1. `provision/smb_container/entrypoint.sh` が `/usr/sbin/sshd` をデーモン化して野良バックグラウンド起動し、`exec smbd --foreground --no-process-group` のみを `tini` 配下で監視していたため、`sshd` が落ちても自動復旧せず `docker logs` にも理由が残らなかった。
  2. `provision/smb_container/compose.smb.yaml` の `healthcheck` が `smbd` のみを見ており、`sshd` 停止を検知できなかった。
  3. SSH ホスト鍵が `/var/lib/ml-smb` に永続化されておらず、コンテナ再作成のたびに鍵が変わって `ml-gate` の `known_hosts` と不一致になり得た。

## 段階 1: 計画

### 変更対象と契約（公開仕様）

1. **`provision/smb_container/Dockerfile`**
   - `/usr/sbin/sshd` を実体コピーして `/usr/local/sbin/ml-smb-sshd` を作成（シンボリックリンクではなく実体コピーにより `/proc/<pid>/comm` および `/proc/<pid>/exe` の双方を `ml-smb-sshd` にし、ホスト側の `pkill sshd` / `killall sshd` / `pidof sshd` を回避する）。
   - `/etc/ssh/sshd_config.d/ml-smb.conf` に `PidFile /run/ml-smb-sshd.pid` を追加する。
   - `/var/lib/ml-smb/ssh_host_keys` を作成する。

2. **`provision/smb_container/entrypoint.sh`**
   - SSH ホスト鍵を `/var/lib/ml-smb/ssh_host_keys`（永続ボリューム `ml_smb_state` 配下）へ保存・復元する：
     - 永続ディレクトリに鍵が無ければ、既存の `/etc/ssh/ssh_host_*_key` を取り込むか `ssh-keygen -A` で生成して保存する。
     - 起動ごとに `/var/lib/ml-smb/ssh_host_keys` から `/etc/ssh/` へコピーし、秘密鍵 `0600`・公開鍵 `0644`・`root:root` を強制する（権限緩みによる起動失敗も防止）。
   - 起動前に `/usr/local/sbin/ml-smb-sshd -t` で設定と鍵を検証する。
   - `/usr/local/sbin/ml-smb-sshd -D -e -o PidFile=/run/ml-smb-sshd.pid` を専用スーパーバイズ関数で監視し、異常終了時は stderr（`docker logs`）へ終了ステータスを記録して 2 秒後に自動再起動する（`smbd` を止めないため、稼働中 VM の `~/nas`・`~/datasets` マウントを切断しない）。
   - `smbd --foreground --no-process-group` を並列起動して待機し、`SIGTERM`/`SIGINT` 受信時または `smbd` 終了時に `ml-smb-sshd` スーパーバイザを停止してきれいに終了する。

3. **`provision/smb_container/compose.smb.yaml`**
   - `healthcheck` に `/run/ml-smb-sshd.pid` と `/proc/<pid>/comm == "ml-smb-sshd"` の検証を追加する（`$` を使わない `python3` ワンライナーにして Compose 変数展開事故を防ぎ、TCP 接続も行わないため SSH ログを汚さない）。

4. **ドキュメント**
   - `CHANGELOG.md` の `## [Unreleased]` に追記。
   - `docs/operator-setup.md` の `ml-smb` セクションに、既存コンテナの更新手順（`up -d --build`）およびホスト鍵永続化を整合させる（必要な最小限のみ）。

### テスト観点（`tests/provision/test_iso_and_smb.py`）

- `Dockerfile`: `/usr/local/sbin/ml-smb-sshd` への実体コピー、`PidFile /run/ml-smb-sshd.pid`、公開鍵認証のみの設定。
- `entrypoint.sh`: `bash -n` 構文チェック、`/var/lib/ml-smb/ssh_host_keys` へのホスト鍵永続化、`/usr/local/sbin/ml-smb-sshd` を `-D -e` で起動しスーパーバイズ再起動すること（生の `/usr/sbin/sshd` を直接起動していないこと）、`SIGTERM`/`SIGINT` での協調終了、`smbd --foreground --no-process-group` の維持。
- `compose.smb.yaml`: `healthcheck` が `smbd`（`testparm` / `smbcontrol`）と `ml-smb-sshd`（`/run/ml-smb-sshd.pid` / `ml-smb-sshd`）の両方を検証していること、macvlan と永続ボリュームの維持。
- 実コンテナ検証（段階 4 の隔離ローカルコンテナ、本番ネットワーク非接続）：
  - `docker build` 成功
  - 起動後に `/proc/<pid>/comm == "ml-smb-sshd"` かつ `/run/ml-smb-sshd.pid` が一致
  - `pkill -x sshd` を打っても `ml-smb-sshd` が死なないこと
  - `ml-smb-sshd` を直接 `kill -9` しても `smbd` の PID が変わらず、`ml-smb-sshd` が 2 秒後に自動再起動し、`docker logs` に記録が出ること
  - `healthcheck` コマンドが正常時は 0、`ml-smb-sshd` 停止中は非 0 を返すこと
  - コンテナ停止時に速やかに終了すること

### 設計境界・リスク確認

- `src/mlgate_core/`・`src/mlgate_adapters/` には変更なし（境界違反なし）。
- 秘密情報は一切 git に含めない。テストおよびローカル検証で本番セグメント（`192.168.200.0/22`）や本番 NAS に一切接続しない。
- リスク：`entrypoint.sh` が `exec smbd` から子プロセス待機に変わるため、`tini` からの `SIGTERM` で `smbd` と `ml-smb-sshd` が確実に終了してハングしないことをローカル Docker 検証で確認する。

## 段階 2〜5 の実施結果・自己レビュー

- **段階 2（テスト実装）**: `tests/provision/test_iso_and_smb.py` の `TestSmbContainer` を更新し、新仕様の 3 件が red になることを確認。
- **段階 3（機能実装）**: `provision/smb_container/{Dockerfile,entrypoint.sh,compose.smb.yaml}` を実装し、`just run` green を確認。
- **段階 4（自己レビュー・ローカル隔離 Docker 検証）**:
  - 初期実装のバイナリ名 `ml-smb-sshd` は `sshd` を部分文字列として含むため、ホスト側が `-x` なしの `pkill sshd` や `pkill -f sshd` を使った場合にヒットするリスクを検出。バイナリ名・PID ファイルを `/usr/local/sbin/ml-smb-ctl` / `/run/ml-smb-ctl.pid` に変更し、`comm`・`exe`・`cmdline` のすべてから `sshd` を排除した。
  - `apt-get install openssh-server` がイメージ内にデフォルトホスト鍵を残す問題を検出し、`Dockerfile` で `rm -f /etc/ssh/ssh_host_*_key*` を追加して初回起動時に固有鍵を生成・永続化する形に修正した。
  - 隔離ローカルコンテナ（`--network none` + 一時ボリューム）で以下すべてを確認：
    - 全プロセスの `comm`/`exe`/`cmdline` に `sshd` 部分文字列 0 件
    - `compose.smb.yaml` と同一の `healthcheck` コマンド成功
    - `ml-smb-ctl` を `kill -9` 後も `smbd` の PID 不変のまま 2 秒後に自動復旧し `docker logs` に記録出力
    - `docker stop` が 1 秒未満でクリーン終了
    - コンテナ再作成をまたいで ED25519 ホスト鍵指紋が完全一致
- **段階 5（ドキュメント）**: `CHANGELOG.md` と `docs/operator-setup.md` を最小差分で同期。
