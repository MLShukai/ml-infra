# ソフトウェア構成（v2.2 叩き台）

最終更新: 2026-12-16
関連: `02_user_management_spec.md`、`07_test_environment.md`、`10_machine_onboarding.md`

---

## 1. 方針

- **旧 v1（物理マシン相乗り＋`agent/`）のコードは互換シムを残さずクリーンに作り直す**
- **ドメインの中身（`mlgate_core`）と外部 I/O（`mlgate_adapters`）を厳格に分離する。** Discord・Proxmox API・Tailscale API・`ml-smb` 操作・SQLite・Prometheus はすべて差し替え口（`Protocol`）の向こう側に置き、コアはそれらを一切 import しない
- コアは CLI（`mlgatectl`）からも Discord Bot からも無人導入 HTTP ハンドラからも同じユースケースとして呼べるようにし、実機なしで全ロジックを数秒で単体テストできるようにする

## 2. 全体レイヤ構成

```
        入口（呼び出す側）                         コア（mlgate_core）                       出口（差し替え口 / mlgate_adapters）
┌──────────────────────────────┐     ┌──────────────────────────────────┐     ┌────────────────────────────────────────┐
│ Discord アダプタ (discord.py) │──▶│ ユースケース                      │──▶│ Registry     (SQLite WAL)               │
│ CLI アダプタ (mlgatectl)      │──▶│  register / key / request         │──▶│ Hypervisor   (単体 Proxmox VE HTTP API) │
│ 無人導入 HTTP (/pve-install)  │──▶│  shutdown / start / extend        │──▶│ SmbGateway   (ml-smb ユーザー・領域管理)│
│ 定期処理 (スケジューラ)        │──▶│  clone / destroy / desktop        │──▶│ Tailscale    (Invite & Policy ACL API)  │
└──────────────────────────────┘     │  pve_install / onboard / status   │──▶│ Metrics      (Prometheus + file_sd)     │
                                     │ Best-Fit 配置・FIFO 予約・権限判定 │──▶│ Notifier     (Discord / console / mem)  │
                                     │ 純粋な表示変換 render()            │     │ KeyInspector / Clock / GitSource        │
                                     └──────────────────────────────────┘     └────────────────────────────────────────┘
```

### 2.1 差し替え口（Ports）

| ポート | 本番アダプタ | 単体テスト・開発用アダプタ |
|---|---|---|
| `Registry` | SQLite（WAL モード） | SQLite（一時ファイル） |
| `Hypervisor` | 各単体 Proxmox VE ノードの REST API クライアント（`httpx`、ノード別 API トークン） | メモリ上の偽 Proxmox（VM・3 階層ディスク・GPU 着脱・QEMU Guest Agent をシミュレート） |
| `SmbGateway` | UGREEN NAS 上の `ml-smb`（標準 Debian Samba コンテナ、`.200.3`）への SSH による同一 `uid` Samba アカウント作成・ロック・削除および `/srv/ml/users/<user>` 管理 | メモリ／一時ディレクトリ上の偽実装 |
| `Tailscale` | Tailscale HTTP API（メンバー招待＋ACL Policy 更新） | 偽クライアント |
| `Metrics` | Prometheus HTTP API ＋ 稼働 VM 用 `file_sd_configs` 書き出し | 決めたメトリクス値を返す偽実装 |
| `Notifier` | Discord Bot / Webhook | `console`（開発既定）、`memory`（テスト検証用） |
| `Clock` | 実システム時刻（UTC） | 任意の時刻へ進められる `FakeClock` |
| `GitSource` | `ml-infra` リポジトリ取得 | ローカルディレクトリ参照 |

## 3. 設定と秘密情報

- 環境名は `ML_GATE_ENV`（`dev` / `test` / `prod`）で切り替え、`config/<env>.toml` を `pydantic-settings` で読み込んで起動時に型検証する
- **秘密情報は環境変数のみで渡す**（`config/<env>.toml` や git には一切書かない。本番は `/etc/ml-gate/env` 権限 `0600`、開発は `.env`）
- `prod` 以外の環境では、Bot の全投稿末尾に `[dev]` / `[test]` を自動付与する

## 4. リポジトリ構成（目標形）

```
ml-infra/
├── machines.yaml           # GPU 種別・単体 Proxmox ノード（3 階層ストレージ込み）・Flavor の宣言
├── alerts/                 # Prometheus アラートルール
├── config/                 # dev.toml / test.toml / prod.toml（秘密情報なし）
├── src/
│   ├── mlgate_core/        # 純粋ドメイン（ユースケース・スケジューラ・answer.toml 生成・render・ports）
│   └── mlgate_adapters/    # discord / cli / http_install / sqlite / proxmox / smb / tailscale / prometheus / notify / git
├── provision/              # 共通自動導入 ISO 生成スクリプト、ノード受け入れ（追加プール・VFIO・Firewall）、VM テンプレート構築、ml-smb 構成
├── e2e/                    # 使い捨て単体 Proxmox VE による結合試験環境
├── tests/                  # 単体テスト・render スナップショット・層境界テスト・E2E シナリオ
├── justfile                # setup / format / test / test-fast / type / run / pve-iso / e2e-*
└── pyproject.toml          # Python 3.12+、uv、pytest、pyright（src/ は strict）、ruff
```
