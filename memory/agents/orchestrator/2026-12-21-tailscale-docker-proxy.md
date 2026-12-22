# Task Record: Docker Tailscale Proxy (`compose.tailscale-proxy.yaml`)

## 段階 1: 計画

### 目的

ホスト PC の Tailscale プロファイル（個人 Tailnet 等）を毎回 `ML Infra` へ Switch せずに、Docker コンテナ経由で `ML Infra` Tailnet および Subnet Router 配下（`192.168.201.0/24`–`203.0/24`、管理網含む `192.168.200.0/22`）へ接続できるようにする。

- 既定起動（パターン 1）: 特権不要の userspace モード（`TS_USERSPACE=true`）で SOCKS5 (`127.0.0.1:1055`) / HTTP Proxy (`127.0.0.1:1056`) を提供し、SSH / VSCode Remote-SSH / Web UI / RDP (`ssh -L`) を利用可能にする。
- オプション起動（`--profile desktop`）: Sunshine / Moonlight（TCP + UDP）および RDP (`3389/tcp`) をホストの `127.0.0.1` から特定 VM（`ML_DESKTOP_HOST`）へ透過転送できるようにする。

### 設計判断と根拠

1. **配置**: リポジトリルート直下に `compose.tailscale-proxy.yaml` を置く（`compose.dev.yaml` / `compose.e2e.yaml` と同じ命名規則）。一般利用者が単独でダウンロード・実行しやすくするため、独自 Dockerfile やカスタムスクリプトを使わず公式イメージ `tailscale/tailscale:stable` のみで構成する。
2. **Sunshine / Moonlight 対応を `--profile desktop` の別サービス `ts-desktop` に分けた理由**:
   - Tailscale の userspace SOCKS5（`TS_USERSPACE=true`）は `UDP ASSOCIATE` 非対応であり、Moonlight の UDP ストリーム（`47998–48000`, `48002`, `48010/udp`）を運べない。
   - 公式 `containerboot` の `TS_TAILNET_TARGET_IP`（`TS_USERSPACE=false` + `NET_ADMIN` + `/dev/net/tun` + `net.ipv4.ip_forward=1`）は、`! -i tailscale0` の全 TCP/UDP パケットを指定 IP へ DNAT + SNAT + TCP MSS クランプでカーネル空間転送する（Subnet Router 越しの `192.168.201.x` も `netip.ParseAddr` で通る）。
   - `TS_TAILNET_TARGET_IP` は全ポートを DNAT するため `ts-proxy`（`1055`/`1056`）と同一コンテナには同居できない。別サービス（`--profile desktop`）に分離することで:
     - 普段のパターン 1 運用は特権・`/dev/net/tun` 不要で、ローカルの `3389` / `47984–48010` ポートも占有しない。
     - `ML_DESKTOP_HOST` を切り替えて `ts-desktop` だけ再作成しても、`ts-proxy` の進行中 SSH / VSCode セッションが切れない。
3. **ACL と認証**: `ml-infra` の Tailscale ACL は `ts_email` 単位で許可するため、タグ付き Auth Key は不可。対話ログイン（個人アカウントで `ML Infra` Tailnet を選択）を前提とし、名前付きボリューム（`ml-infra-tailscale-proxy-state`, `ml-infra-tailscale-desktop-state`）に状態を永続化する。
4. **セキュリティ不変条件**: すべてのホスト公開ポートは必ず `127.0.0.1:` に限定バインドし、`privileged: true` や Auth Key のハードコードは行わない。

### テスト観点（`tests/test_tailscale_proxy_compose.py`）

- `compose.tailscale-proxy.yaml` が妥当な YAML であり、`name` と `ts-proxy` / `ts-desktop` サービス、永続ボリュームを定義していること
- 全サービスの全 `ports` が `127.0.0.1:` バインドであること、`privileged` 未使用であること、秘密情報（`tskey-` 等）を含まないこと
- `ts-proxy` が `TS_USERSPACE="true"`、`TS_SOCKS5_SERVER=0.0.0.0:1055`、`TS_OUTBOUND_HTTP_PROXY_LISTEN=0.0.0.0:1056`、`--accept-routes`、`TS_STATE_DIR=/var/lib/tailscale`、healthcheck、`profiles` なしであること
- `ts-desktop` が `profiles=["desktop"]`、`TS_USERSPACE="false"`、`TS_TAILNET_TARGET_IP` に `ML_DESKTOP_HOST` 必須展開、`--accept-routes`、`NET_ADMIN`、`/dev/net/tun`、`net.ipv4.ip_forward="1"`、RDP (`3389/tcp`) と Sunshine TCP (`47984, 47989, 47990, 48010`)・UDP (`47998, 47999, 48000, 48002, 48010`) の全ポートを `127.0.0.1:` で公開していること
- `docker compose -f compose.tailscale-proxy.yaml config` が構文検証を通ること（`docker` CLI 利用可能時）

### ドキュメント更新対象

- `docs/user-guide.md`: Docker Tailscale プロキシ利用ガイド（パターン 1 + `--profile desktop` の Sunshine / Moonlight・RDP 手順、macOS/Linux/Windows の SSH 設定、トラブルシューティング）
- `README.md`: `compose.tailscale-proxy.yaml` への導線を追記
- `CHANGELOG.md`: `## [Unreleased]` に追記

## 段階 3 での計画外判断と理由

- **`ML_DESKTOP_HOST` の必須チェックを Compose 変数補間（`${ML_DESKTOP_HOST:?...}`）から `ts-desktop` の `entrypoint` へ移動**:
  - Docker Compose v2 は無効プロファイル内の変数補間もパース時に評価するため、`${ML_DESKTOP_HOST:?...}` を書くと既定起動（`docker compose -f compose.tailscale-proxy.yaml up -d`）が `ML_DESKTOP_HOST` 未設定で失敗する。
  - `TS_TAILNET_TARGET_IP: "${ML_DESKTOP_HOST:-}"` とし、`ts-desktop` の `entrypoint` で `: "$${TS_TAILNET_TARGET_IP:?...}"; exec /usr/local/bin/containerboot` を実行することで、既定起動を阻害せず `--profile desktop` 起動時のみ明確に未設定エラーを出せるようにした（テストも合わせて更新）。

## 段階 4: 自己レビュー

- `compose.tailscale-proxy.yaml` と `tests/test_tailscale_proxy_compose.py` の差分を通しで確認。
- 仕様準拠・セキュリティ不変条件（全ポート `127.0.0.1` 限定バインド、`privileged` 未使用、秘密情報なし）・`mlgate_core` 非接触・テストの公開契約検証・本番 IP 非混入（`198.51.100.10` 利用）を確認。整理点なし。

## 設計改訂（2026-12-22）: ローカル WireGuard L3 ゲートウェイへ一本化

- ユーザー要望（「`ping` や一般的な感覚でそのまま `192.168.201.x` へ接続したい」「Linux / macOS / Windows の導入方法も記載」）を受け、SOCKS5 (`ts-proxy`) + ポート転送 (`ts-desktop`) + `~/.ssh/config` `ProxyCommand` 方式を廃止し、**単一コンテナ `ts-proxy`（Tailscale TUN `--accept-routes` + ローカル WireGuard `127.0.0.1:51820/udp` + `MASQUERADE` + `TCPMSS`）** へ一本化した。
- `provision/tailscale_proxy/Dockerfile`（`tailscale/tailscale:stable` + `wireguard-tools` + `wireguard-go`）と `entrypoint.sh`（カーネル WireGuard 優先・`wireguard-go` 自動フォールバック、鍵のボリューム永続化、`client.conf` 生成）を追加。
- `provision/tailscale_proxy/proxy_ctl.py` を WireGuard ゲートウェイ向けに刷新（`up` でビルド・起動・ログイン待機・`artifacts/ml-infra-wg.conf` (`0600`) 出力、`wg-up`/`wg-down` で Unix `wg-quick` 操作、`status` で Tailscale + `wg show wg0` 表示、`down -v` でボリューム＋生成設定リセット）。
- `justfile` の `windows-shell` に Git Bash を維持し、`just ts-up` / `ts-wg-up` / `ts-wg-down` / `ts-logs` / `ts-status` / `ts-down` へ整理。
- Docker イメージビルドおよび `--network=none` 隔離コンテナでの `entrypoint.sh` 動作検証まで完了。
