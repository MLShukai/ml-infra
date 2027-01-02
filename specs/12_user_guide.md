# 利用者向けの案内（v2.2）

> *最終更新: 2026-12-30 / 置き場所: `#general` ピン留め（1 画面サマリー）。`#readme` 自動同期は [`docs/discord-readme.md`](../docs/discord-readme.md)、詳細手順は [`docs/user-guide.md`](../docs/user-guide.md) を参照。*

______________________________________________________________________

## ML VM の使い方

### 1. 初回準備（*最初の一度だけ*）

1. **Discord のサーバー DM 受信を ON** にし、手元で **SSH 公開鍵**（`ssh-keygen -t ed25519`）と **Tailscale** を用意します。
2. **`/register`** で *ユーザー名・SSH 公開鍵・Tailscale アカウント*（メール、または GitHub 連携なら `username@github`）を登録します（鍵の追加・削除は **`/key add|remove|list`**）。
3. 届いた招待から **`ML Infra`** Tailnet に参加し、Tailscale アプリで **`ML Infra`** を選択／**Switch** します。
> 💡 *個人 Tailnet のままだと繋がりません。切り替えずに使いたい場合は [`docs/user-guide.md`](../docs/user-guide.md) の Docker + WireGuard 経由手順を利用できます。*

### 2. VM を作って使う

- **`#status`**（または **`/status`** / **`/status mine`** / **`/status config`**）で空き状況・搭載 CPU や現在の設定（VM 上限・利用期間・リソース上限等）を確認し、**`/request flavor:4060-1 duration:1d`** で作成します（*`cpu-4` / `cpu-8` / `cpu-16` で GPU なし VM も作成可、`vcpus` / `ram_gb` で制限内のカスタム指定可、`node` で配置先ノード指定可、`image:desktop` で GUI・RDP・Sunshine 対応*）。
- 数十秒で **固定 IP（`192.168.201.x`〜`203.x`）** と `ssh` コマンドが届きます（*満杯時は先着予約になり、起動時に DM 通知*）。
- VM 内は自由な Linux 環境です（**`sudo`**・**`apt`**・**Docker**・**`sudo reboot`** 可）。
> ⚠️ *電源保護のため GPU 電力制限（Power Limit）は変更しないでください（変更時は自動リセット＋警告通知）。*

### 3. 使い終わったら（保存・再開・複製・破棄）

- **`/shutdown <VM名>`** — 環境と固定 IP を残して GPU だけ返却（*期限切れ時も自動実行*）
- **`/start <VM名> [duration] [flavor] [vcpus] [ram_gb]`** — 停止中 VM を再開（*同一ノード内で Flavor・vCPU/RAM 変更可*）
- **`/change <VM名> [flavor] [vcpus] [ram_gb]`** — VM の Flavor や vCPU / メモリ割り当てを変更（*稼働中は期限を維持して再起動反映、停止中・予約中も変更可*）
- **`/restart <VM名>`** — 稼働中 VM を GPU・期限を保持したまま Proxmox 側から再起動（*設定反映・ハング復旧に利用*）
- **`/extend <VM名> <duration>`** — 予約競合がなければ期限延長
- **`/clone <元VM> [新VM]`** — 停止中 VM の `/` を丸ごと複製して新実験を開始
- **`/rename <VM名> <新VM名>`** — VM の名称を変更（*稼働中・停止中・予約中いずれも可、固定 IP 不変*）
- **`/destroy <VM名>`** — VM とローカルディスクを破棄（*確認ボタンあり。保有上限があるため不要分は破棄。現在の上限は `/status config` または `/status mine` で確認*）

### 4. ホーム直下（`~/`）のフォルダと寿命

- **`~`（システム）**: コード・ツール用。`shutdown` で残り、`/clone` で複製、`/destroy` で消滅。
- **`~/fast` / `~/hdd`**（*搭載機のみ*）: 高速 SSD / 大容量 HDD。`shutdown` で残り、`/destroy` で消滅（`/clone` 時は空）。
- **`~/nas`**: **自分専用の永続フォルダ**。**`/destroy` しても残ります**（*複数 VM から同時読み書き可*）。
- **`~/datasets`**: 共有データセット置き場。誰でも読めて追加も可（*変更・削除は配置した本人のみ*）。

> *詳しい手順（SSH 鍵・VSCode・RDP / Sunshine・トラブル対応）は [`docs/user-guide.md`](../docs/user-guide.md) を参照してください。*
