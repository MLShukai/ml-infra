# ソフトウェア構成（叩き台 v0.1）

最終更新: 2026-12-12
関連: `02_user_management_spec.md`、`07_test_environment.md`

---

## 1. 方針

- **機能の中身（コア）と、Discord を切り離す。** Discord は入口と出口の1つにすぎず、コアは Discord を知らない
- コアは、CLI からも同じように呼べるようにする。Discord がなくても、全機能を開発・試験できる
- 外部とつながる部分（SSH、Tailscale、Prometheus、通知、時計）は、すべて差し替えられる形にする。試験では偽物に替える

## 2. 構成

```
            入口（呼び出す側）                     コア                          出口（呼ばれる側）
┌───────────────────────────┐     ┌──────────────────────────┐     ┌──────────────────────────────┐
│ Discord アダプタ（discord.py） │──▶│ ユースケース               │──▶│ Registry（SQLite）             │
│ CLI アダプタ（mlgatectl）      │──▶│  register / key / request │──▶│ MachineAgent（SSH → mlgate）   │
│ 定期処理（スケジューラ）        │──▶│  release / wipe / delete  │──▶│ Tailscale（HTTP API）          │
└───────────────────────────┘     │  package / config / status│──▶│ Metrics（Prometheus HTTP API） │
                                    │ 状態遷移・検証・権限        │──▶│ Notifier（Discord / 画面 / メモリ）│
                                    └──────────────────────────┘     │ Clock、GitSource              │
                                                                       └──────────────────────────────┘
```

### 2.1 コア（`mlgate_core`）

- ユースケースは、`Actor`（誰が、どの権限で）と引数を受け取り、結果のデータを返す。Discord のオブジェクトは一切受け取らない
- 権限の判定（利用者か管理者か）もコアで行う。入口側は「この人は管理者ロールを持っている」という事実を `Actor` に詰めて渡すだけにする
- 通知は「誰に・どの種類の知らせを・どの内容で」というデータ（`Notification`）としてコアが作り、`Notifier` に渡す。宛先は `dm:<user>`、`channel:activity`、`channel:admin` のような論理名にする（実際のチャンネル ID はアダプタ側の設定で決まる）

### 2.2 入口

| 入口 | 役割 |
|---|---|
| Discord アダプタ | スラッシュコマンドとボタンを `Actor`＋引数に変換してコアを呼び、結果を表示用のデータに変換して返す。Discord のロールから `Actor` の権限を決める |
| CLI アダプタ `mlgatectl` | 同じユースケースをコマンドラインから呼ぶ。開発環境では `--as alice` で誰としても実行できる（本番では管理者の操作用） |
| 定期処理 | 期限切れの確認、イベントの取り込み、削除の実行、git の同期などを、時刻に合わせてコアに依頼する |

### 2.3 表示

- コアの結果を Discord のメッセージ（本文、埋め込み、ボタン）に変える処理は、**純粋な関数**（`render(result) -> DiscordMessage`）にする。`DiscordMessage` は自前のデータクラスで、送るのは Discord アダプタだけ
- これにより、表示の内容は Discord なしでスナップショットテストできる

### 2.4 出口

| 差し替え口 | 本番 | 開発・試験 |
|---|---|---|
| `Registry` | SQLite | SQLite（一時ファイル） |
| `MachineAgent` | SSH で各マシンの `mlgate` を呼ぶ | 偽物（呼び出しを記録し、決めた結果を返す）、または試験環境の VM |
| `Tailscale` | Tailscale API | 偽物の HTTP サーバー |
| `Metrics` | Prometheus | 決めた値を返す偽物、または試験環境の Prometheus |
| `Notifier` | Discord | 画面に出すだけ（`console`）、メモリにためる（`memory`、テスト用） |
| `Clock` | 実際の時刻 | 進められる時計 |
| `GitSource` | `ml-infra` リポジトリ | 手元のディレクトリ |

## 3. 設定

- **環境の名前**を `ML_GATES_ENV`（`dev` / `test` / `prod`）で決め、`config/<env>.toml` を読む
- **秘密情報は環境変数だけ**で渡す（設定ファイルにも git にも入れない）。本番は `/etc/ml-gates/env`、開発は `.env`（git 管理外）から読む

| 種類 | 例 | 置き場所 |
|---|---|---|
| 秘密情報 | `DISCORD_TOKEN`、`TS_OAUTH_CLIENT_ID`、`TS_OAUTH_CLIENT_SECRET`、`RESTIC_PASSWORD` | 環境変数 |
| 環境ごとの設定 | Discord のサーバー ID とチャンネル ID（`status`、`activity`、`commands`、`admin`、`alerts`）、ロール ID、`Notifier` の種類、Prometheus の URL、レジストリの場所、`machines.yaml` の場所、tailnet 名 | `config/<env>.toml` |
| 個別の上書き | 上の設定のどれでも | 環境変数 `MLGATES_<セクション>__<キー>`（例: `MLGATES_DISCORD__CHANNEL_ADMIN`） |

- 設定の読み込みは pydantic-settings を使い、型と必須項目を起動時に検証する
- 開発（`dev`）の既定値は `notifier = "console"` にする。Discord のトークンがなくても全機能が動く
- `prod` 以外で動いているときは、Bot の投稿の末尾に環境名（例: `[test]`）を付ける。試験用の投稿を本番と取り違えないため

## 4. 試験の分け方

| 試験 | 対象 | Discord |
|---|---|---|
| コアの単体テスト | ユースケース、状態遷移、検証、権限 | 不要 |
| 表示のスナップショットテスト | `render` の出力 | 不要 |
| Discord アダプタの契約テスト | 偽のインタラクションを入れて、正しいユースケースが正しい引数で呼ばれるか | 不要 |
| 結合試験 | 試験環境の VM 上の `mlgate`、Prometheus など（CLI アダプタから操作） | 不要 |
| Discord の動作確認 | 権限の設定、本人だけに見える返信、ボタン、DM が届くか | 試験用サーバーで最小限だけ |

- Discord に依存するのは最後の1つだけになる。試験用サーバーで確かめるのは「Discord の仕組みとして正しく見えるか」に絞る

## 5. リポジトリの構成（案）

```
ml-gates/
├── src/mlgate_core/        # ユースケース、状態遷移、差し替え口（Protocol）
├── src/mlgate_adapters/    # discord/、cli/、sqlite/、ssh/、tailscale/、prometheus/、notify/
├── agent/                  # マシン側の mlgate、mlgate-keys（標準ライブラリだけで書く）
├── config/                 # dev.toml、test.toml、prod.toml（秘密情報は入れない）
├── tests/                  # 単体テスト、表示のテスト、Discord アダプタの契約テスト
├── e2e/                    # 結合試験: Dockerfile、answer.toml、first-boot.sh、tofu/、machines.test.yaml、シナリオ（07 §4.0）
├── compose.e2e.yaml        # 結合試験用コンテナ定義（KVM / QEMU / OpenTofu / apt-cacher-ng / just）
├── justfile                # setup / format / test / type / run / pve-base / e2e-up / e2e-test / e2e-down
└── pyproject.toml          # uv、pytest、pyright（strict）
```

- マシン側の `agent/` も、判定のロジックは純粋な関数にして単体テストする。systemd や sshd が絡む部分は試験環境の VM で確かめる

## 6. ml-gates の自動更新

ml-gates は、自分のコードの main ブランチを見て、自分で更新する。人が ml-gates に入って作業しなくてよいようにする。

1. 5分ごとに main を確認する（`ml-infra` の確認と同じ仕組み）
2. 新しいコミットがあっても、**CI（GitHub Actions）が成功したコミットだけ**を取り込む
3. 取り込む前に、レジストリのバックアップ（`02` §14）を1回取る
4. `uv sync` → データベースの移行（マイグレーション）→ Bot と定期処理を再起動する
5. マシン側の `agent/`（`mlgate`、`mlgate-keys`）が変わっていれば、全マシンに配る（構成管理の `mlgate` デプロイだけを流す）
6. 起動後の確認（Bot が Discord につながる、全マシンの `mlgate` に届く）が通れば完了。`#ml-admin` に、前のコミットと新しいコミットを投稿する

- 確認が通らなければ、前のコミットとバックアップに戻して再起動し、`#ml-alerts` に知らせる。戻したコミットは、次の新しいコミットが来るまで取り込まない
- マシン側の `mlgate` は、古い形式の `state.json` も読めるようにしておく（更新の途中で、新旧が混ざっても壊れないように）
- 占有中のマシンに配っても、利用者のプロセスには触れない（`mlgate` の入れ替えと設定の再読み込みだけ）
