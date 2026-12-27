# ml-infra

単体 Proxmox VE ノード上でオンデマンド GPU VM を運用するための機械学習クラスタ管理インフラです（`ml-gate` コントロールプレーン、`ml-smb` Samba ゲートウェイ、無人ノードプロビジョニング、監視、Proxmox E2E 試験環境）。

[![Test](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml)
[![Type Check](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml)
[![Format & Lint](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/MLShukai/ml-infra/blob/main/LICENSE)

## 目次

- [概要](#%E6%A6%82%E8%A6%81)
- [構成](#%E6%A7%8B%E6%88%90)
- [セットアップとコンテナ開発](#%E3%82%BB%E3%83%83%E3%83%88%E3%82%A2%E3%83%83%E3%83%97%E3%81%A8%E3%82%B3%E3%83%B3%E3%83%86%E3%83%8A%E9%96%8B%E7%99%BA)
- [コマンドと CLI](#%E3%82%B3%E3%83%9E%E3%83%B3%E3%83%89%E3%81%A8-cli)
- [利用者と運用者のガイド](#%E5%88%A9%E7%94%A8%E8%80%85%E3%81%A8%E9%81%8B%E7%94%A8%E8%80%85%E3%81%AE%E3%82%AC%E3%82%A4%E3%83%89)
- [開発への参加](#%E9%96%8B%E7%99%BA%E3%81%B8%E3%81%AE%E5%8F%82%E5%8A%A0)

## 概要

Discord から独立した GPU VM を申請し、Tailscale Subnet Router 経由で直接接続（SSH / VSCode / RDP / Sunshine）できます。作業データは 3 階層のローカルストレージ（`~/`・`~/fast`・`~/hdd`）と共有 NAS（`~/nas`・`~/datasets`）に分けて利用します。

- **コントロールプレーン（`ml-gate` / `192.168.200.2`）**: 純粋ドメインコア（`src/mlgate_core/`）と各アダプタ（Discord / `mlgatectl` / HTTP 無人導入 / スケジューラ / SQLite WAL / Proxmox VE API v2 / SSH / Tailscale API / Prometheus / `restic`）を分離。
- **単体 Proxmox VE GPU ノード（`192.168.200.20–199`）**: Corosync 非構成の独立ホスト群。VFIO PCIe GPU パススルー、ZFS（`local-zfs`・`fast`）＋ LVM-thin（`hdd`）、ホスト側 Firewall 隔離、Debian 13 テンプレート（`default`・`desktop`）を具備。
- **貸し出し VM（`192.168.201.1–192.168.203.254`）**: 不変の固定 IP、完全な `sudo` 権限、Cloud-Init＋QGA 初期化、ホーム直下マウント（`~/fast`・`~/hdd`・`~/nas`・`~/datasets`）。
- **Samba ゲートウェイ（`ml-smb` / `192.168.200.3`）**: UGREEN NAS 上の専用 Debian Samba コンテナ（macvlan 10GbE）で、`~/nas` と Sticky Bit 保護の `~/datasets` を配信。
- **プロビジョニングと E2E**: 共用無人 PVE ISO・レスキュー SSH ISO ビルダー、ノード自動受け入れ、監視テンプレート（`alerts/`）、10 シナリオの使い捨て Proxmox E2E スイート（`e2e/`）を同梱。

> *各ガイドや日本語設計仕様書の入口は [利用者と運用者のガイド](#%E5%88%A9%E7%94%A8%E8%80%85%E3%81%A8%E9%81%8B%E7%94%A8%E8%80%85%E3%81%AE%E3%82%AC%E3%82%A4%E3%83%89) を参照してください。*

## 構成

| パス                   | 役割                                                                                                                              |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `src/mlgate_core/`     | 純粋ドメイン型、`machines.yaml` パーサー、Best-Fit / FIFO スケジューラ、ユースケース、純粋 `render`（Python 標準ライブラリのみ）  |
| `src/mlgate_adapters/` | Discord Bot・`mlgatectl`・`ml-gate` デーモン・`http_install`・SQLite WAL・Proxmox・SMB・Tailscale・Prometheus・`restic`・git 同期 |
| `provision/`           | 無人 PVE ISO / レスキュー ISO（`pve_iso/`・`rescue_iso/`）、`ml-smb`（`smb_container/`）、ノードオンボード、監視テンプレート      |
| `e2e/`                 | 使い捨て Proxmox VE E2E 自動化、OpenTofu 定義（`t-gate`・`t-smb`）、`machines.test.yaml`、偽 GPU SMI                              |
| `config/` / `alerts/`  | 環境別 TOML（`dev`/`test`/`prod`、*秘密情報は環境変数のみ*）および Prometheus アラートルール（`mlgate.rules.yml`）                |
| `tests/`               | 単体・render スナップショット・アダプタ契約・レイヤー・フック・インストーラテスト、10 件の `@pytest.mark.e2e` シナリオ            |

## セットアップとコンテナ開発

開発・テスト・型チェック・pre-commit は [`compose.dev.yaml`](compose.dev.yaml) の `dev` コンテナ内で実行します。

```sh
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
cp .env.example .env
docker compose -f compose.dev.yaml up -d dev
docker compose -f compose.dev.yaml exec dev just run
```

> *ローカルのベアメタル環境（Python 3.12+ / [uv](https://docs.astral.sh/uv/) / [just](https://just.systems/)）では `just setup`（`uv venv --clear` + `uv sync` + `pre-commit install`）で構築できます。*

## コマンドと CLI

| レシピ / コマンド             | 説明                                                                                                              |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `just setup`                  | `.venv/` 再作成・依存関係と pre-commit 導入                                                                       |
| `just format`                 | pre-commit フック（ruff・mdformat・codespell 等）を実行                                                           |
| `just test` / `test-fast`     | pytest 実行（`test` はカバレッジ付き、`test-fast` は `slow` / `e2e` 除外）                                        |
| `just type`                   | pyright 実行（`src/` は strict、その他は standard）                                                               |
| `just run`                    | `format` → `test` → `type` を順に実行（**コミット前の必須ゲート**）                                               |
| `just clean`                  | ビルド・カバレッジ・キャッシュ生成物を削除                                                                        |
| `just pve-base` / `e2e-*`     | `compose.e2e.yaml` による使い捨て PVE 構築・配備（`up`）・試験（`test`）・破棄（`down`）                          |
| `just gate-*` / `ctl`         | `./install.sh` 各ステージ（`bootstrap`/`nas`/`backup-init`/`monitoring`/`check`/`enable`/`discord`）・`mlgatectl` |
| `just pve-iso` / `rescue-iso` | 無人 Proxmox VE インストーラ ISO・事前調査用 SystemRescue SSH ISO を生成                                          |
| `just ts-up` / `ts-wg-up`     | Docker Tailscale + ローカル WireGuard L3 ゲートウェイ（`compose.tailscale-proxy.yaml`）の操作                     |
| `uv run mlgatectl --help`     | コントロールプレーン CLI（ユーザー・鍵・VM・設定・ノード・`tick`・`backup`）                                      |
| `uv run ml-gate --help`       | コントロールプレーンデーモン（HTTP インストールサーバー・スケジューラ・Discord Bot）                              |

<details>
<summary>ホストに just がない場合の Proxmox E2E 実行例（詳細: specs/07_test_environment.md）</summary>

ホストに `just` がある場合は [`compose.e2e.yaml`](compose.e2e.yaml) 側へ自動委譲されます。ない場合はコンテナ内から直接実行します。

```sh
docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base

docker compose -f compose.e2e.yaml up -d --build e2e
docker compose -f compose.e2e.yaml exec -T e2e just e2e-up
docker compose -f compose.e2e.yaml exec -T e2e just e2e-test
docker compose -f compose.e2e.yaml exec -T e2e just e2e-down
docker compose -f compose.e2e.yaml down
```

</details>

## 利用者と運用者のガイド

- **利用者ガイド**: [`docs/user-guide.md`](docs/user-guide.md) — 登録、Tailnet 切替（*任意の Docker + WireGuard 経由 [`compose.tailscale-proxy.yaml`](compose.tailscale-proxy.yaml) 含む*）、`/request`、フォルダ寿命、VM 管理、トラブル対応。
  > *`#ml-readme` 自動同期用の最小案内は [`docs/discord-readme.md`](docs/discord-readme.md)、Discord ピン留め用サマリーは [`specs/12_user_guide.md`](specs/12_user_guide.md) にあります。*
- **運用者ガイド**: [`docs/operator-setup.md`](docs/operator-setup.md)（`ml-gate` / `ml-smb` / 監視 / Discord 構築）、[`docs/os-install.md`](docs/os-install.md)（共用 USB による Proxmox VE 無人導入）、[`specs/`](specs/)（日本語設計仕様書）。

## 開発への参加

プロジェクト構成・設計ルール・テスト戦略・Git 運用は [CONTRIBUTING.md](CONTRIBUTING.md) を参照してください。

## ライセンス

MIT — 詳細は [LICENSE](LICENSE) を参照してください。
