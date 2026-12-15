# /status と監視 仕様書（叩き台 v1.0）

最終更新: 2026-12-15
関連: `02_user_management_spec.md`（Bot、`mlgate` CLI）／ `05_discord_spec.md`（チャンネル）／ `08_core_tools.md`（ツールの選定）／ Whiteboard の「/status と監視」ページ

---

## 1. 範囲

- Discord から全マシンの今の状態を見られるようにする（`/status` と `#ml-status`）
- 異常を管理者に知らせる（アラート）
- 範囲外: グラフ（Grafana は入れない）

## 2. 構成

```
各 ML マシン                                  ml-gates
┌───────────────────────────┐               ┌──────────────────────────────┐
│ mlgate tick（1分ごと）      │               │ Prometheus（30秒ごとに収集）   │──▶ /status、#ml-status（Bot が問い合わせる）
│  └▶ mlgate.prom を書き出す  │◀── 収集 ────│   └▶ アラートルール（git）      │
│ node_exporter               │               │ Alertmanager                  │──▶ #ml-alerts（Discord に直接通知）
│  （textfile collector で    │               │ node_exporter（ml-gates 自身） │
│   mlgate.prom も公開）      │               └──────────────────────────────┘
└───────────────────────────┘
イベント（明け渡し・期限切れなど）は、今まで通り Bot が SSH で `mlgate events` を取りに行く
```

| 部品 | 置き場所 | 入れ方 |
|---|---|---|
| node_exporter | 全 ML マシンと ml-gates | Debian のパッケージ（`prometheus-node-exporter`）。textfile collector を有効にする |
| `mlgate tick` | 全 ML マシン | 1分ごとに占有状態・GPU・プロセスの持ち主を調べ、`mlgate.prom` に書き出す（§3） |
| Prometheus | ml-gates | Debian のパッケージ。収集間隔は30秒、データの保持は2日 |
| Alertmanager | ml-gates | Debian のパッケージ。Discord への通知機能（`discord_configs`）を使う |
| アラートルール | git（`ml-infra/alerts/`） | ml-gates が git の変更を見つけたら取り込み、Prometheus を再読み込みする |

- GPU 専用の exporter は入れない。`mlgate` がもともと `nvidia-smi` / `rocm-smi` を呼んで GPU の持ち主を調べるので、そのついでに使用率なども書き出す。NVIDIA と AMD を同じ形で扱える
- Prometheus と Alertmanager は ml-gates 上で動かす。台数が少ないので Raspberry Pi で足りる見込み（試験環境で確かめる）

## 3. `mlgate` が書き出すメトリクス

`/var/lib/prometheus/node-exporter/mlgate.prom`（一時ファイルに書いてから置き換える）

| メトリクス | ラベル | 内容 |
|---|---|---|
| `mlgate_holder_info` | `user` | 占有者（いなければ出さない） |
| `mlgate_holder_expires_seconds` | — | 占有の期限（UNIX 時刻） |
| `mlgate_queue_length` | — | 予約の数 |
| `mlgate_queue_info` | `user`、`position` | 予約者と順番 |
| `mlgate_last_holder_info` | `user` | 最後の占有者 |
| `mlgate_maintenance` | — | メンテナンス中なら 1 |
| `mlgate_leftover_info` | `user`、`kind`（`process` / `container`） | 残りプロセスの持ち主 |
| `mlgate_logged_in_info` | `user` | ログイン中のユーザー |
| `mlgate_nas_mounted` | — | `/nas` がマウントできていれば 1 |
| `mlgate_gpu_info` | `gpu`、`name` | GPU の名前 |
| `mlgate_gpu_utilization_ratio` | `gpu` | 使用率（0〜1） |
| `mlgate_gpu_memory_used_bytes` / `_total_bytes` | `gpu` | VRAM |
| `mlgate_gpu_temperature_celsius` | `gpu` | 温度 |
| `mlgate_gpu_power_watts` | `gpu` | 電力 |
| `mlgate_gpu_user_memory_bytes` | `gpu`、`user`、`kind`（`process` / `container`） | GPU を使っている人と、その人が使っている VRAM |
| `mlgate_tick_timestamp_seconds` | — | 最後に書き出した時刻（書き出しが止まっていないかの確認用） |

CPU・メモリ・ディスクは node_exporter の標準のメトリクスを使う。

**GPU の情報の取り方**

- NVIDIA の場合
  - `nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits`
  - `nvidia-smi --query-compute-apps=gpu_uuid,pid,used_memory --format=csv,noheader,nounits`
- AMD の場合: `amd-smi` か `rocm-smi` の JSON 出力を使う（調査事項 #5）

**プロセスの持ち主の判定**

- PID から `/proc/<pid>/cgroup` を読み、どの cgroup に属しているかで判定する
- `user-<uid>.slice` の中（UID が 20000〜59999）: その UID の利用者（SSH でログインして直接動かしたプロセス）
- `docker-<id>.scope` の中: Docker コンテナのプロセス。`mlgate.keep=true` ラベルのあるコンテナは、管理者やシステムのものとして扱う。それ以外は、そのマシンの占有者（占有者がいなければ `last_holder`）のものとみなす
- それ以外: システムか管理者のプロセスとして扱い、利用者ごとの集計には入れない

**残りプロセス（`leftover`）**: 占有者がいないマシンで動き続けている、管理者以外の利用者のプロセスと、`mlgate.keep` ラベルのない Docker コンテナ。期限が切れたあとも動いているジョブなどが該当する。コンテナは `last_holder` のものとして表示する。

## 4. 表示する状態

上から順に判定し、最初に当てはまったものを表示する。

| 表示 | 条件（PromQL の考え方） |
|---|---|
| ⚫ 応答なし | `up{job="node"} == 0`、または `mlgate_tick_timestamp_seconds` が3分以上前 |
| 🟡 メンテ中 | `mlgate_maintenance == 1` |
| 🔴 占有中 | `mlgate_holder_info` がある |
| 🟠 空き（残りあり） | `mlgate_leftover_info` がある |
| 🟢 空き | 上のどれでもない |

- 「空き（残りあり）」のマシンに `/request` すると、残っているプロセスは止められる（`02_user_management_spec.md` §6）。申請する前に、この表示で分かる

## 5. `/status` コマンド

| 書き方 | 表示 |
|---|---|
| `/status` | 全マシンの一覧 |
| `/status tag:multigpu` など | 対象を絞った一覧 |
| `/status mine` | 自分が占有・予約しているマシンと、自分の残りプロセスがあるマシン |
| `/status <マシン名>`（1台に決まるとき） | 詳細表示 |

- 返信は本人にだけ見える。全員で見る一覧は `#ml-status` の常設メッセージ（§6）
- Bot は Prometheus の HTTP API に問い合わせて表示を作る。［更新］ボタンを押すと問い合わせ直す
- 一覧と詳細の両方に［更新］ボタンを付ける。一覧には、詳細を開くためのマシン選択メニューも付ける

### 5.1 一覧表示（1行に1台）

```
🔴 gpu-b   [nvidia multigpu]  @alice 残り18時間・予約1     GPU 92%・80/96GB
🟠 gpu-c   [nvidia]           @bob のジョブが動作中         GPU 100%・20/24GB
🟢 gpu-a   [nvidia]           —                             GPU 0%・0/24GB
⚫ gpu-d   [nvidia]           12分前から応答なし
```

- 並び順はマシン定義（`machines.yaml`）の順にする
- GPU 欄には、全 GPU の使用率の平均と、VRAM の合計を出す
- 1ページ20台までにする。超えたらページ送りのボタンを付ける（Discord の埋め込みの文字数制限に収めるため）
- 末尾に「取得: 12:34」の形で、データの時刻を出す
- 「応答なし」の経過時間は、最後に `up == 1` だった時刻から計算する（保持期間の2日以内であれば分かる）

### 5.2 詳細表示

| 項目 | 内容 |
|---|---|
| 占有 | 占有者、期限（残り時間）、予約者（順番付き） |
| GPU（1枚ずつ） | `0: RTX 4090  92%  22.1/24GB  71°C  350W  @alice` |
| CPU・メモリ | 負荷（load1 / コア数）、メモリの使用量 |
| ディスク | `/` と `/home` の使用率 |
| NAS | マウントできているか |
| ログイン中 | ユーザーの一覧 |
| 残りプロセス | 利用者ごと・種類ごと（プロセス / コンテナ） |
| パッケージ | 同期できているか（レジストリから） |
| データの時刻 | 最後に収集できた時刻 |
| タグ・IP・接続先 | タグ、LAN の IP、Tailscale の名前（`<host>.<tailnet>.ts.net`） |

## 6. ステータスチャンネル（`#ml-status`）

- 専用のチャンネル `#ml-status` に、一覧表示と同じ内容のメッセージを常設する。利用者が状況を見ながら `/status` などのスラッシュコマンドを直接打てるよう `Send Messages` を許可し、人間の通常テキスト投稿は Bot が自動削除する
- 常設メッセージには［自分のマシン］ボタンと詳細表示用のマシン選択メニューを永続ビューとして付け、操作結果は本人にだけ見える返信（ephemeral）で返す
- Bot は1分ごとに Prometheus に問い合わせ、内容が変わっていればメッセージを書き換える（投稿を増やさない）
- メッセージの扱い（ID の保存、消されたときの再投稿、台数が多いときの分割）は `05_discord_spec.md` §5.1

## 7. アラート（`#ml-alerts`）

アラートルールは git（`ml-infra/alerts/`）で管理する。変更の履歴を git で追える。

| アラート名 | 条件 | 既定のしきい値 |
|---|---|---|
| `MachineDown` | `up{job="node"} == 0` が続く | 5分 |
| `MlgateTickStale` | `mlgate_tick_timestamp_seconds` が古い | 5分 |
| `DiskUsageHigh` | `/` か `/home` の使用率 | 90% |
| `GpuTemperatureHigh` | `mlgate_gpu_temperature_celsius` | 85°C |
| `NasNotMounted` | `mlgate_nas_mounted == 0` | 5分 |
| `BackupStale` | ml-gates のバックアップが最後に成功した時刻（restic のジョブが textfile に書き出す） | 2時間 |

- Alertmanager の Discord 通知（Webhook）で `#ml-alerts` に投稿する。同じアラートはまとめて1回だけ送り、解消したら「解消」を送る（`send_resolved: true`）
- 繰り返しの通知は、解消しないまま長く続いたときだけにする（`repeat_interval: 24h`）
- `MachineDown` は通知に `@ml-admin` を含める（テンプレートでロールをメンションできるかは調査事項 #8）
- タグやマシンごとにしきい値を変えたいときは、ルールの中で書き分ける（マシンのタグはラベルとして Prometheus に渡す）
- パッケージの同期失敗は、レジストリにある情報なので、Bot が直接 `#ml-alerts` に投稿する

## 8. データ

- 状態の履歴は Prometheus が2日分だけ持つ。レジストリには状態を保存しない
- アラートの状態（発生中か、解消したか）は Alertmanager が持つ

## 9. 決定ログ

- 状態の収集とアラートは、Prometheus と Alertmanager に任せる。`mlgate` は状態と GPU の情報を textfile に書き出すだけにする
- GPU 専用の exporter は入れない（`mlgate` が書き出す）
- `#ml-status` に常設のメッセージ（［自分のマシン］ボタン・詳細選択メニュー付き）を置き、`/status` 等のコマンドも `#ml-status` でそのまま実行できるようにする（人間の通常投稿は Bot が自動削除）。`/status` とボード UI の返信は本人にだけ見せる
- グラフは今は作らない（Grafana は入れない）
- アラートのしきい値は既定値のままにし、git で管理する
- GPU を使っている人は cgroup で判定する。Docker コンテナは、占有者（いなければ最後の占有者）のものとみなす
- 空いているマシンに前の人のプロセスが残っている場合は「空き（残りあり）」と表示する。次に占有した人が来た時点で、そのプロセスを止める
- 「空いている1台だけを取る」指定は作らない

## 10. 未決事項

- AMD の情報を `amd-smi` と `rocm-smi` のどちらで取るか（調査事項 #5）
- Alertmanager の Discord 通知で、`@ml-admin` をメンションできるか（調査事項 #8）
