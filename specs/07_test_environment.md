# 試験環境 計画（v2.2 叩き台）

最終更新: 2026-12-16
目的: 本番の GPU ノードや利用者に一切触れずに、コントロールプレーン（`ml-gate`）、Proxmox 無人導入 HTTP エンドポイント、単体 Proxmox VE API 連携、3 階層ストレージとホーム直下マウント（`~/fast`・`~/hdd`・`~/nas`・`~/datasets`）、`ml-smb` 連携、Tailscale ACL を一貫して検証する

---

## 1. 3 段階の試験方針

1. **単体テスト（手元・CI で数秒）**
   - `mlgate_core` の全ユースケース（Best-Fit ノード選択、`allow_flavors` と複合 GPU マップ判定、厳密 FIFO 予約引き当て、固定 IP 採番・維持・解放、`/shutdown`・`/start`・`/extend`・`/clone`・`/destroy`、無人導入 `POST /pve-install` の既知 MAC 応答・2 周目ロック拒否・未知 MAC 通知、純粋 `render` スナップショット）を偽アダプタと一時 SQLite で決定的に検証する
2. **結合試験（使い捨て Proxmox VE 上での E2E）**
   - KVM の入れ子仮想化を使い、QEMU 上に使い捨ての **単体 Proxmox VE（システム `local-zfs` ＋ 仮想追加ディスクによる `fast` / `hdd` プール）** と **`t-smb`（Samba ゲートウェイ役）** を立ち上げ、本物の Proxmox API と SMB 越しに全シナリオを通して検証する
3. **実機での確認（物理マシン 1 台）**
   - 共通インストール USB（`--fetch-from http`）での無人 Proxmox 導入、物理 GPU の VFIO パススルー着脱、`desktop` イメージでの RDP・Sunshine ストリーミングを実機で確かめる

- **本番との完全隔離**: 本番セグメント（`192.168.200.0/22`）、本番 Discord、本番 Tailnet、本番 NAS には開発・テストから一切接続しない

## 2. 結合試験の環境構成（`e2e/`）

```
Linux ホスト（x86-64、/dev/kvm、nested virtualization 有効）
└─ compose.e2e.yaml コンテナ（QEMU / OpenTofu / apt-cacher-ng / just）
   └─ VM: 使い捨て単体 Proxmox VE（試験セグメント 192.168.248.0/22、local-zfs + fast + hdd）
      ├─ t-gate        (ml-gate: CLI mlgatectl / レジストリ / 無人導入 HTTP / Prometheus)
      ├─ t-smb         (標準 Debian Samba ゲートウェイ: 個人 /nas と Sticky Bit 付き /datasets)
      ├─ tpl-debian-*  (ゲスト VM テンプレート。偽 nvidia-smi / amd-smi 入り)
      └─ <動的生成 VM> (ml-gate が Proxmox API で作成・起動・停止・複製・破棄する貸し出し VM)
```

## 3. 結合試験の主要シナリオ

| # | シナリオ | 確かめること |
|---|---|---|
| 1 | `/register` → `/request` → SSH・UID・`sudo`・ホーム直下マウント | VM が起動し、固定 IP で SSH ログインでき、**ゲスト内と `t-smb` の UID/GID が一致し**、`sudo apt` や `--user` なしの Docker コンテナからも `~/fast`・`~/hdd`・`~/nas`・`~/datasets` に読み書きできる |
| 2 | VM 間の横通信（同一ユーザー許可・他ユーザー遮断）と管理網アクセス遮断 | `alice` の VM 内から `bob` の VM や Proxmox `:8006`・`t-gate`・NAS 本体へ通信できず（Proxmox Firewall で DROP）、ゲートウェイ・`t-smb:445`・同一ユーザー（`alice`）の他の `running` VM には届く |
| 3 | `~/datasets` の共有と他人の削除防止 | `alice` が `~/datasets/ds1` を作ると `bob` の VM から読めるが、`bob` が `sudo rm -rf ~/datasets/ds1` を実行しても `Permission denied` で消えず、`alice` 本人なら消せる |
| 4 | `/shutdown` → `/start`（固定 IP と全ディスク維持） | `~`・`~/fast`・`~/hdd` にファイルを書いて `/shutdown` すると GPU 枠が空き、その後 `/start` すると**同じ固定 IP** で全ファイルがそのまま残っている |
| 5 | 空き枠なし時の予約キューと期限切れ自動 `shutdown` | 満杯時に `/request` すると `create_queued` になり、先行 VM が期限切れになると自動で `stopped` になって予約 VM が起動する |
| 6 | `/extend` の競合判定 | 予約待ちが 0 件なら延長でき、競合予約があるときは拒否される |
| 7 | `/clone`（システム環境のみ複製＋空の `~/fast`・`~/hdd`） | `stopped` の VM を `/clone` すると新しい固定 IP の独立 VM ができ、**`~`（システム環境）のファイルは引き継がれ、`~/fast` と `~/hdd` は空の新規領域になり**、元 VM を `/destroy` しても壊れない |
| 8 | マルチ GPU ノードでの枚数変更 `/start` と `allow_flavors` 制限 | マルチ GPU ノードでは `/start` 時に枚数を変更でき、`allow_flavors: [4060-2]` のノードには `4060-1` が割り当てられない |
| 9 | 無人導入 HTTP エンドポイント（`POST /pve-install`） | 登録済み未ロック MAC には `install_disk` のみを指定した `answer.toml`（200）を返し、2 回目の POST は 403 でブロック、未知 MAC は 404 を返して `#admin` 通知が出る |
| 10 | `/destroy` と `/delete` → `/restore` → 完全削除 | `/destroy` で `/`・`~/fast`・`~/hdd` の全ボリュームが消え IP がプールに戻り、`~/nas` は残る。利用者削除の実行で全 VM と `~/nas` が消える |
