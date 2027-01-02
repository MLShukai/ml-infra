## ML GPU クラスタの使い方

Discord から専用 GPU VM を借りて、SSH・VSCode・リモートデスクトップで開発できます。
📖 **詳細ガイド**: https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md

> 💡 **Tailnet 切替が必須です**: 接続時は個人用ではなく招待された **`ML Infra`** を選択／**Switch** してください（別 Tailnet のままだと `192.168.201.x` に繋がりません）。*切り替えずに使いたい場合は、詳細ガイドの Docker + WireGuard 手順（`just ts-up`）を利用できます。*

### 最短スタート（初回〜接続）

1. 手元で **SSH 公開鍵**・**Tailscale** を用意し、このサーバーの **DM 受信を ON** にします。
2. **`/register`** で *ユーザー名・SSH 公開鍵・Tailscale アカウント*（メール、または GitHub 連携なら `username@github`）を登録します。
3. 届いた招待から **`ML Infra`** に参加し、Tailscale アプリで **`ML Infra`** に切り替えます。
4. **`#status`** で空きを確認 → **`/request flavor:4060-1 duration:1d`** → 届いた固定 IP へ **`ssh <ユーザー名>@<固定IP>`** で接続します。

### コマンド早見表

- **`/register`** : 初回登録・Tailscale アカウント変更
- **`/status [mine | config | <ノード名>]`** : 空き状況・自分の VM/容量・現在設定・ノード詳細（*管理者は `users` で全体確認*）
- **`/request <flavor> [duration] [image] [name] [vcpus] [ram_gb] [node]`** : VM 作成（*`cpu-4`/`cpu-8` で GPU なし可、`vcpus`/`ram_gb` でカスタム可、`node` で配置先指定可、満杯時は自動予約、`image:desktop` で GUI*）
- **`/shutdown <vm>`** : 環境と固定 IP を残して GPU 返却（*期限切れ時は自動実行*）
- **`/start <vm> [duration] [flavor] [vcpus] [ram_gb]`** : 停止中 VM を再開（*同一ノード内で `flavor` / `vcpus` / `ram_gb` 変更可*）
- **`/change <vm> [flavor] [vcpus] [ram_gb]`** : VM の Flavor や vCPU / メモリ割り当てを変更（*稼働中は期限維持で再起動反映*）
- **`/restart <vm>`** : 稼働中 VM を GPU・期限を保持したまま Proxmox 側から再起動
- **`/extend <vm> <duration>`** : 期限延長 ／ **`/clone <元VM> [新VM]`** : 停止中 VM 複製 ／ **`/rename <vm> <新名>`** : 名称変更
- **`/destroy <vm>`** : VM とローカルディスク破棄（*保有上限あり。現在の上限・期間設定は `/status config` で確認、`~/nas` は残ります*）
- **`/desktop <vm>`** : GUI パスワード再発行 ／ **`/key list|add|remove`** : SSH 公開鍵管理

> *詳細ガイド（SSH 鍵作成・VSCode・RDP / Sunshine・フォルダ寿命・Docker 経由接続・トラブル対応）は [GitHub の user-guide.md](https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md) をご覧ください。*
