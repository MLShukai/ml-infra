# `/status` と監視 仕様書（v2.2 叩き台）

最終更新: 2026-12-16
関連: `01_resources.md`（ノード・Flavor）／ `02_user_management_spec.md`（VM 状態）／ `03_vm_templates.md`（ゲスト側 exporter）／ `05_discord_spec.md`（チャンネル表示）

---

## 1. 範囲

- Discord からクラスタ全体の空き GPU 枠・物理ノード状態・自分の VM 一覧を見られるようにする（`/status` と `#status` 常設ボード）
- 物理ノード・ストレージ・バックアップの異常を管理者に知らせる（`#alerts`）
- 範囲外: グラフ表示（Grafana は入れない）、利用者が自分の VM 内で意図的にサービスを止めたことに対するアラート発報

## 2. 構成

```
Proxmox 物理ノード (.200.20〜)               ml-gate (.200.2)
┌────────────────────────────┐             ┌────────────────────────────────┐
│ node_exporter (ホスト死活・ │◀── 収集 ────│ Prometheus (30秒ごと)           │──▶ /status、#status
│   CPU・メモリ負荷)          │             │  └▶ アラートルール (git)        │    (レジストリ状態 + メトリクス)
└────────────────────────────┘             │ Alertmanager                    │──▶ #alerts (Webhook)
                                           └────────────────────────────────┘
稼働中ゲスト VM (.201.1〜203.254)                    ▲
┌────────────────────────────┐                      │
│ node_exporter + GPU timer  │◀───── 収集 ──────────┘
│ (GPU 使用率・VRAM・温度)    │  ※ running 中の VM だけを file_sd_configs に出力
└────────────────────────────┘
```

- **なぜ GPU メトリクスをゲスト VM 側から取るか**: GPU を VFIO で VM にパススルーしている間は、物理ホスト側のドライバが `vfio-pci` になるためホストからは `nvidia-smi` / `amd-smi` が見えない。そのため `default`・`desktop` テンプレート内に軽量なメトリクス出力タイマーを入れておき、`running` 中の VM だけを Prometheus の収集対象（`file_sd_configs`）に載せる
- **利用者の `sudo` 自由度との両立**: 利用者が自分の VM 内で `node_exporter` を止めている場合でも死活アラートは鳴らさず、`/status` の GPU 使用率表示を `—` にするだけで正常稼働として扱う。一方で **電源容量保護のための GPU 電力制限** は `ml-gate`（ホスト外側）の 1 分定期処理から QEMU Guest Agent 経由で検査・自動リセットし、変更・設定ファイル改ざん・監視失敗（QGA 停止や不正応答・GPU 検出数不足）を検知した際に `#alerts` へ警告（変更リセット時は所有者 DM も）を通知する。
- **VFIO パススルー＋ゲスト内 `sudo` の前提と限界**: パススルー GPU の制御レジスタはゲストカーネルへ委譲されているため、ゲスト内で `root` がドライバ・管理バイナリ・QGA 自体を意図的に乗っ取るケースをソフトウェアだけで完全に防ぐことはできない。本仕組みは信頼関係ベースの共用クラスタにおけるデフォルト適用・うっかり解除の自動修復・改ざん検知を目的とし、物理電源の最終防衛が必要なマルチ GPU サーバーではホスト外側の IPMI/PDU 電力監視と併用する。

## 3. 収集するメトリクス

### 3.1 Proxmox 物理ノード側と `ml-gate` 公開メトリクス

- 各 Proxmox ノードには標準の `prometheus-node-exporter` のみを入れ、ホストの死活（`up{job="pve_node"}`）と CPU・メモリ負荷を収集する（`file_sd_configs` に `maintenance="true|false"` ラベルを付与し、節電・保守のために `/maintenance <node> on` で電源を落としたノードでは `NodeDown` アラートを抑止する）
- 3 階層ストレージプール（`local-zfs`・`fast`・`hdd`）の容量使用率は、Proxmox ホスト側に独自スクリプトを置かず、`ml-gate` が 1 分ごとの定期処理で Proxmox API（`/nodes/{node}/storage`）から取得して `mlgate_node_storage_used_bytes` / `_total_bytes` として公開する
- Prometheus の TSDB は保持期間 `2d`・容量上限 `1GB`（`--storage.tsdb.retention.time=2d --storage.tsdb.retention.size=1GB`）とし、USB SSD 起動の Raspberry Pi（`ml-gate`）では既定の `/var/lib/prometheus/metrics2` を使う。microSD 起動で書き込み寿命を守る場合は外付け USB SSD 等の専用領域を `PROMETHEUS_TSDB_PATH` に指定し、systemd / `journald` と共有される小容量 `tmpfs`（`/run`）への直接配置は避ける

### 3.2 ゲスト VM 側（`default` / `desktop` テンプレート内）

1 分ごとの systemd timer で `nvidia-smi` または `amd-smi` / `rocm-smi` を呼び、`/var/lib/prometheus/node-exporter/mlgate_vm.prom` に原子的に書き出す。

| メトリクス | ラベル | 内容 |
|---|---|---|
| `mlgate_gpu_info` | `gpu`、`name` | GPU のインデックスとモデル名 |
| `mlgate_gpu_utilization_ratio` | `gpu` | GPU 使用率（0〜1） |
| `mlgate_gpu_memory_used_bytes` / `_total_bytes` | `gpu` | VRAM 使用量・総量 |
| `mlgate_gpu_temperature_celsius` | `gpu` | GPU 温度（°C） |
| `mlgate_gpu_power_watts` | `gpu` | 消費電力（W） |
| `mlgate_gpu_power_limit_watts` | `gpu` | 現在の適用電力上限（W） |
| `mlgate_gpu_power_limit_target_watts` | `gpu` | `/etc/mlgate/power-limit.json` に設定された目標電力上限（W） |

## 4. `/status` と `#status` の表示

Bot は **レジストリ（`nodes`・`vms` テーブルの割り当て・予約状態）** と **Prometheus のメトリクス（ホスト死活・ZFS 空き・稼働 VM の GPU 使用率）** を組み合わせて表示を作る。

### 4.1 クラスタ一覧表示（`/status` および `#status` 常設メッセージ）

物理ノードごとに「あといくつ GPU が空いているか」「搭載 CPU（`cpu_label` 上書きまたは自動検出した `inventory.cpu_model` の短縮名）と空き／1VM 上限の vCPU・RAM がどれだけあるか」「誰の VM が何台動いているか」を 1 行〜数行で把握できるようにする。あわせて GPU 種別ごとの予約待ち件数を末尾に出す。

```
🟢 pve-4060-a     [rtx-4060 空き 1/1]                  Ryzen 9 7950X・空き 32/32c・60/60GB  稼働 0・停止 1
🔴 pve-4060-dual  [rtx-4060×2 空き 0/1 (セット枠)]     Ryzen 9 7950X・空き 16/32c・36/60GB  @alice (4060-2 (16c/24GB) 残り18h / GPU 85%)
🔴 pve-radeon-a   [r9700 + 9060xt 空き 0/1 (セット枠)] Xeon E5-2680 v4・空き 0/20c・0/96GB  @bob (radeon-set 残り2d / GPU 70%)
⚫ pve-5070ti-a   [rtx-5070ti 空き 1/1]                Ryzen 7 8700G                        8分前から応答なし

予約待ち: rtx-4090 (1件: @dave 4090-4)
利用可能な枠 (Flavor): 4060-1 (VRAM 8GB), 4060-2 (VRAM 16GB), radeon-set (VRAM 48GB), 5070ti-1 (VRAM 16GB) ...
取得: 12:34 JST
```

**ノードの状態アイコン**:
- ⚫ **応答なし**: Proxmox ホストの `up{job="pve_node"} == 0`
- 🔧 **メンテ中**: `nodes.maintenance == 1`
- 🟢 **全 GPU 空き**: 搭載 GPU がすべて未割り当て
- 🟡 **一部空き**: 一部の GPU が稼働中だが、まだ空き GPU がある
- 🔴 **満杯**: 搭載 GPU がすべて稼働中 VM に割り当てられている

常設メッセージ（`#status`）には永続ビューとして **［自分の VM］ボタン**・**［現在の設定］ボタン** と **ノード詳細メニュー**（説明欄に短縮 CPU 名と状態を併記）を付け、押した人には本人だけに見える返信（ephemeral）を返す。また、ノード詳細の許可 Flavor 欄でも各 Flavor 名の隣に合計 VRAM 量（例: `4060-2 (VRAM 16GB)`）を表示する。なお、`/request`・`/start` の `flavor` を含むスラッシュコマンド補完候補は原則 ID 的な値のみを返すが、ノード選択系の補完（`/request` の `node`・`/status`・`/maintenance`・`/reboot`）は表示ラベルに CPU 名を併記し実体（`value`）をノード名とする（`05_discord_spec.md` §1）。

### 4.2 自分の VM 一覧（`/status mine` または［自分の VM］ボタン）

自分が保持している未破棄 VM を状態ごとに一覧表示し、固定 IP・残り時間・GPU 使用率に加えて **各 VM のディスク実使用量（シンプロビジョニング実消費量／割当上限）および合計** を確認できるようにする（Proxmox API `/nodes/{node}/storage/{pool}/content` から停止中 VM も含めて取得）。

```
あなたの VM（3 / 上限 5 台）:
▶️ alice-llm   [running]       192.168.201.12  (pve-4060-dual / 4060-2)  残り 18時間  GPU 85%・13.6/16GB  💾 18.0GB/620GB (/:12.0GB, fast:6.0GB)
⏸️ alice-base  [stopped]       192.168.201.10  (pve-4060-a / 4060-1)     停止中（再開: /start alice-base）  💾 9.4GB/120GB
⏳ alice-train [create_queued] 192.168.201.15  (4090-4)                  予約 1番目

合計: 稼働 1 / 停止 1 / 予約 1 | ディスク実使用 27.4GB / 割当 740GB
```

### 4.3 現在のクラスタ設定表示（`/status config` または［現在の設定］ボタン）

全利用者（`ml-user`・`ml-admin`）向けに、現在のクラスタ設定（1 人あたりの VM 上限 `vm.max_per_user`、カスタム上限 `vm.max_vcpus` / `vm.max_ram_gb`、最小・既定・最大利用期間、期限切れ前通知、SSH 鍵上限など）の全体実効値、Flavor／ノード別の個別上書き設定、および **各 Flavor の既定値と 1VM あたりの最大割当可能 vCPU・RAM**（物理ノード搭載量からホスト予約 RAM 4 GB を控除し、`allow_flavors`・GPU 構成・`vm.max_*` 設定を反映した上限）を ephemeral で一覧表示する。Prometheus には依存せず、レジストリから直接読み取る。

### 4.4 全ユーザー VM・ディスク使用状況一覧（`/status users`・管理者専用）

管理者（`ml-admin`）向けに、クラスタ全体の合計（VM 台数・稼働／停止／予約内訳・VM ディスク実使用量合計・ノード別ストレージプール使用率）と、全ユーザー別の VM 保有数・ディスク使用量合計・VM 別内訳を 10 ユーザー/ページで表示する（非管理者からの実行は拒否する）。

### 4.5 ノード詳細表示（`/status <node>`）

- 搭載 GPU 一覧と割り当て先 VM、計算リソース予約状況（vCPU・RAM の予約量・空き量・1VM 上限）、ホストの実測負荷・ローカル ZFS 使用率、CPU モデル名（および `cpu_label` 上書き）、そのノード上に置かれている `running` / `stopped` / `start_queued` VM の件数と内訳を表示する

## 5. アラート（`#alerts`）

アラートルールは git（`ml-infra/alerts/`）で管理し、Alertmanager の Discord Webhook で `#alerts` に通知する（解消時は `send_resolved: true` で通知、継続時は 24 時間ごとに再通知）。

| アラート名 | 条件 | 既定のしきい値 |
|---|---|---|
| `NodeDown` | `maintenance="false"` の Proxmox 物理ノードで `up{job="pve_node"} == 0` が続く（`@ml-admin` メンション） | 5 分 |
| `NodeStorageHigh` | 物理ノードの `/`、または `mlgate_node_storage_*` で報告される `local-zfs` / `fast` / `hdd` プールの使用率が高い | 85% |
| `GpuTemperatureHigh` | 稼働中 VM から報告される `mlgate_gpu_temperature_celsius` が高い | 85°C |
| `GpuPowerLimitExceeded` | 稼働中 VM の適用上限または実消費電力が設定された目標上限（`mlgate_gpu_power_limit_target_watts`）を超過 | 3 分 |
| `BackupStale` | `ml-gate` の restic バックアップ最終成功時刻が古い | 2 時間 |
| `MlGateStorageHigh` | `ml-gate` ホスト自身の `/` ファイルシステム使用率が高い | 85% |
