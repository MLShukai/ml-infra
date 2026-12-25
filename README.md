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
- [コマンドとCLI](#%E3%82%B3%E3%83%9E%E3%83%B3%E3%83%89%E3%81%A8cli)
- [利用者と運用者のガイド](#%E5%88%A9%E7%94%A8%E8%80%85%E3%81%A8%E9%81%8B%E7%94%A8%E8%80%85%E3%81%AE%E3%82%AC%E3%82%A4%E3%83%89)
- [開発への参加](#%E9%96%8B%E7%99%BA%E3%81%B8%E3%81%AE%E5%8F%82%E5%8A%A0)

## 概要

`ml-infra` を使うと、チームメンバーや外部の研究者が Discord から独立した GPU VM を申請し、Tailscale Subnet Router 経由で直接接続（SSH、VSCode、RDP、Sunshine）できます。作業データは 3 階層のローカルストレージ（`~/`、`~/fast`、`~/hdd`）と共有 NAS（`~/nas`、`~/datasets`）に保存できます。

- コントロールプレーン（`ml-gate`、`192.168.200.2`）: 純粋なドメインロジック（`src/mlgate_core/`）を Discord、CLI（`mlgatectl`）、HTTP 無人インストーラ（`POST /pve-install`、`POST /pve-firstboot`）、常駐スケジューラ（`ml-gate`）、SQLite WAL レジストリ、Proxmox VE REST API v2、SSH、Tailscale API、Prometheus/Alertmanager、`restic` バックアップの各アダプタ（`src/mlgate_adapters/`）から分離しています。
- 単体 Proxmox VE GPU ノード（`192.168.200.20–199`）: Corosync クラスタを組まない独立した Proxmox VE ホスト群で、VFIO PCIe GPU パススルー、ZFS（`local-zfs`、`fast`）と LVM-thin（`hdd`）のプール、ホスト側で強制する Proxmox Firewall による隔離、構築済みの Debian 13（Trixie）テンプレート（`default`、`desktop`）を備えます。
- 貸し出し VM（`192.168.201.1–192.168.203.254`）: ユーザーごとの VM として、不変の IP 割り当て、完全な `sudo` 権限、Cloud-Init と QEMU Guest Agent による初期化、ホームディレクトリ直下へのマウント（`~/fast`、`~/hdd`、`~/nas`、`~/datasets`）を備えます。
- Samba ゲートウェイ（`ml-smb`、`192.168.200.3`）: UGREEN NAS 上で稼働する専用の Debian Samba Docker コンテナ（`provision/smb_container/`、macvlan 10GbE）で、ユーザーごとの `~/nas` と Sticky Bit で保護された `~/datasets` を提供します。
- プロビジョニングと E2E: 共用の無人 Proxmox VE ISO ビルダー（`provision/pve_iso/`）、ノードの自動オンボード（`provision/node_onboard/`）、Prometheus/Alertmanager テンプレート（`provision/templates/`、`alerts/`）、10 シナリオを扱う使い捨て Proxmox VE E2E スイート（`e2e/`、`compose.e2e.yaml`、`tests/e2e/`）を含みます。
- ドキュメントと仕様書: 利用者ガイドを [`docs/user-guide.md`](docs/user-guide.md)、運用者セットアップガイドを [`docs/operator-setup.md`](docs/operator-setup.md)、Proxmox VE 無人インストールガイドを [`docs/os-install.md`](docs/os-install.md)、日本語の設計仕様書を [`specs/`](specs/) に用意しています。

## 構成

| パス                   | 役割                                                                                                                                                                                                                                       |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `src/mlgate_core/`     | 純粋なドメイン型、`machines.yaml` パーサー、Best-Fit および FIFO キューのスケジューラ、バリデーション、`answer.toml` レンダラ、ポート、ユースケース、純粋関数 `render(...) -> DiscordMessage`（Python 標準ライブラリのみ）                 |
| `src/mlgate_adapters/` | Discord Bot / Views / Modals、`mlgatectl` CLI、`ml-gate` デーモン、`http_install` サーバー、SQLite WAL レジストリ、Proxmox VE REST API クライアント、`ml-smb` SSH クライアント、Tailscale API、Prometheus、`restic` バックアップ、git 同期 |
| `provision/`           | 無人 PVE ISO ビルダー（`pve_iso/`）、`ml-smb` Docker コンテナ（`smb_container/`）、ノードのオンボードと Debian 13 テンプレートビルダー（`node_onboard/`）、監視テンプレート（`templates/`）                                                |
| `e2e/`                 | 使い捨て Proxmox VE E2E 自動化（`pve-base.sh`、`e2e-up.sh`、`e2e-down.sh`）、OpenTofu 定義（`t-gate`、`t-smb`）、`machines.test.yaml`、偽の `nvidia-smi` / `rocm-smi`                                                                      |
| `config/`              | 環境別 TOML ファイル（`dev.toml`、`test.toml`、`prod.toml`）。秘密情報は環境変数（`.env` / `/etc/ml-gate/env`）のみに配置                                                                                                                  |
| `alerts/`              | Git 管理の Prometheus アラートルール（`mlgate.rules.yml`）                                                                                                                                                                                 |
| `tests/`               | 単体・render スナップショット・アダプタ契約・レイヤー・フック・プロビジョニング・インストーラの各テスト、および 10 件の `@pytest.mark.e2e` Proxmox シナリオ                                                                                |

## セットアップとコンテナ開発

開発、テスト、型チェック、pre-commit による整形はすべて [`compose.dev.yaml`](compose.dev.yaml) で定義された `dev` コンテナ内で実行します。

```sh
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
cp .env.example .env
docker compose -f compose.dev.yaml up -d dev
docker compose -f compose.dev.yaml exec dev just run
```

ローカルのベアメタル環境（Python 3.12 以上、[uv](https://docs.astral.sh/uv/)、[just](https://just.systems/)）でツールを整える場合は、次を実行します。

```sh
just setup   # uv venv --clear, uv sync, pre-commit install
```

## コマンドとCLI

| レシピ / コマンド         | 説明                                                                                                |
| ------------------------- | --------------------------------------------------------------------------------------------------- |
| `just setup`              | `.venv/` を再作成し、依存関係と pre-commit を導入                                                   |
| `just format`             | すべての pre-commit フック（ruff、mdformat、codespell など）を実行                                  |
| `just test`               | カバレッジ付きで pytest を実行                                                                      |
| `just test-fast`          | `slow` と `e2e` を除いて pytest を実行                                                              |
| `just type`               | pyright を実行（`src/` は strict、それ以外は standard）                                             |
| `just run`                | `format`、`test`、`type` を順に実行（コミット前の確認）                                             |
| `just clean`              | ビルド、カバレッジ、キャッシュの生成物を削除                                                        |
| `just pve-base`           | `compose.e2e.yaml` 内で使い捨て Proxmox VE ベースイメージを構築                                     |
| `just e2e-up`             | `compose.e2e.yaml` と使い捨て PVE を起動し、`t-gate` / `t-smb` の配備とオンボードを実行             |
| `just e2e-test`           | `e2e` コンテナ内で全 10 件の Proxmox `@pytest.mark.e2e` シナリオを実行                              |
| `just e2e-down`           | E2E ログを回収し、使い捨て PVE VM の停止と `compose.e2e.yaml` の終了を実行                          |
| `./install.sh`            | ステージ単位の冪等な `ml-gate` ホスト用インストーラ（`bootstrap` / `nas` / `monitoring` など）      |
| `just gate-bootstrap`     | `./install.sh bootstrap` を実行（事前チェック、apt パッケージ、`uv` 仮想環境、SSH 鍵、環境変数）    |
| `just gate-nas`           | `/nas-admin` をマウントし、`no_root_squash` を検証（`./install.sh nas`）                            |
| `just gate-backup-init`   | SFTP 接続を確認し、ローカルおよびリモートの `restic` リポジトリを初期化                             |
| `just gate-monitoring`    | Prometheus、Node Exporter、Alertmanager を設定して再起動                                            |
| `just gate-check`         | 設定、Tailscale OAuth、NAS マウント、`restic` バックアップ、Discord の準備状態を検証                |
| `just gate-enable`        | Discord 設定後に `ml-gate.service` を有効化して起動                                                 |
| `just gate-discord ...`   | 有効な Discord プロファイルの表示または切り替え（`dev` / `prod` / `status`）                        |
| `just pve-iso`            | `provision/pve_iso/build_iso.sh` で無人 Proxmox VE インストーラ ISO を生成                          |
| `just rescue-iso`         | `provision/rescue_iso/build_rescue_iso.sh` で事前調査・初期化用の共通 SystemRescue SSH ISO を生成   |
| `just ctl ...`            | `/etc/ml-gate/env` を読み込んで `sudo` 配下で `mlgatectl` を実行                                    |
| `just ts-up` / `ts-down`  | Docker Tailscale + ローカル WireGuard L3 ゲートウェイ（`compose.tailscale-proxy.yaml`）を起動・停止 |
| `just ts-wg-up` / `down`  | `wg-quick` でホストの WireGuard トンネルを切り替え（Linux / macOS CLI）                             |
| `uv run mlgatectl --help` | コントロールプレーン CLI（`check-config`、ユーザー・鍵・VM・設定・ノード操作、`tick`、`backup`）    |
| `uv run ml-gate --help`   | コントロールプレーンデーモン（HTTP インストールサーバー、定期スケジューラ、Discord Bot）            |

Proxmox E2E の自動化には `justfile` のレシピ（`just pve-base`、`just e2e-up`、`just e2e-test`、`just e2e-down`）を使います。ホストに `just` が入っている場合は、[`compose.e2e.yaml`](compose.e2e.yaml) 側へ自動で委譲されます。詳細は [`specs/07_test_environment.md`](specs/07_test_environment.md) を参照してください。ホストに `just` が入っていない場合は、コンテナ内から実行してください。例えば `docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base` を実行するか、`docker compose -f compose.e2e.yaml up -d --build e2e` のあとに `docker compose -f compose.e2e.yaml exec -T e2e just e2e-up`、`just e2e-test`、`just e2e-down` を順に実行し、最後に `docker compose -f compose.e2e.yaml down` で終了します。

## 利用者と運用者のガイド

- 利用者ガイド: [`docs/user-guide.md`](docs/user-guide.md) に、SSH 鍵の設定、`/register` と Tailnet の切り替え、`/request`、ストレージの寿命、VM のライフサイクル、トラブルシューティングをまとめています。ホストの Tailnet を切り替えずに `192.168.201.x` へ ping・SSH・VSCode・ブラウザ・RDP・Sunshine で直接接続できる、任意のクライアント側 Docker Tailscale + ローカル WireGuard L3 ゲートウェイ（[`compose.tailscale-proxy.yaml`](compose.tailscale-proxy.yaml)）も含みます。このほか、`#ml-readme` に自動同期される最小限の案内は [`docs/discord-readme.md`](docs/discord-readme.md)、Discord ピン留め用の 1 画面サマリーは [`specs/12_user_guide.md`](specs/12_user_guide.md) にあります。
- 運用者セットアップ: [`docs/operator-setup.md`](docs/operator-setup.md)（`install.sh`、`provision/smb_container/`、`just gate-*` / `just ctl`）と [`docs/os-install.md`](docs/os-install.md)（共用 USB による Proxmox VE 無人インストール）があります。

## 開発への参加

プロジェクト構成、設計ルール、テスト戦略、Git 運用については [CONTRIBUTING.md](CONTRIBUTING.md) を参照してください。

## ライセンス

MIT。詳細は [LICENSE](LICENSE) を参照してください。
