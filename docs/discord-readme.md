## 🖥️ ML GPU クラスタの使い方

Discord から自分専用の GPU VM を借りて、SSH・VSCode・リモートデスクトップで開発できます。
📖 **詳細ガイド（GitHub）**: https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md

> **重要（Tailscale の切替）**: VM への接続には、個人アカウントの Tailnet とは別に、招待された **`ML Infra`** を選択してログイン／**Switch（切替）** して接続する必要があります（別 Tailnet のままだと `192.168.201.x` に繋がりません）。普段の Tailnet を切り替えずに使いたい場合は、詳細ガイドの **Docker + WireGuard 経由手順**（`just ts-up`）も利用できます。

### 最短スタート（初回〜接続）

1. 手元で **SSH 公開鍵**・**Tailscale** を用意し、このサーバーの **DM 受信を ON** にします。
2. `/register` で **ユーザー名・SSH 公開鍵・Tailscale メールアドレス** を登録します。
3. 届いた招待から **`ML Infra`** に参加し、Tailscale アプリで **`ML Infra` を選択／Switch して接続** します。
4. `#ml-status` で空きを確認 → `/request flavor:4060-1 duration:1d` → 返ってきた固定 IP へ `ssh <ユーザー名>@<固定IP>` で接続します。

### コマンド早見表

- `/register` : 初回登録・Tailscale メール変更
- `/status [mine | <ノード名>]` : 空き状況・自分の VM/ディスク使用量一覧・ノード詳細（管理者は `users` で全ユーザー一覧）
- `/request <flavor> [duration] [image] [name]` : GPU VM 作成（満杯時は自動予約、`image:desktop` で GUI）
- `/shutdown <vm>` : 環境と固定 IP を残して GPU 返却（期限切れ時は自動実行）
- `/start <vm> [duration] [flavor]` : 停止中 VM を再開（マルチ GPU 機は `flavor` 変更可）
- `/extend <vm> <duration>` : 稼働中の期限延長 ／ `/clone <元VM> [新VM]` : 停止中 VM の複製
- `/rename <vm> <new_name>` : 自分の VM の名称変更（稼働中・停止中・予約中いずれも可）
- `/destroy <vm>` : VM とローカルディスクを破棄（上限 5 台。`~/nas` は残ります）
- `/desktop <vm>` : GUI 一時パスワード再発行 ／ `/key list|add|remove` : SSH 公開鍵管理

### 詳細ガイドの目次（GitHub）

- 全体の流れ・事前準備（SSH 鍵作成・Tailscale の **`ML Infra`** 選択／Switch・DM 設定）
- 初回登録 (`/register`) と **`ML Infra`** Tailnet への参加・切替
- 空き確認・GPU VM 作成 (`/request`・`default` / `desktop` の選び方)
- VM への接続（SSH・VSCode Remote-SSH・RDP / Sunshine・Docker + WireGuard 経由）
- フォルダ構成とデータの寿命（`~`・`~/fast`・`~/hdd`・`~/nas`・`~/datasets`）
- 日常の VM 管理（停止・再開・延長・複製・破棄・SSH 鍵管理）
- チャンネル使い分け・よくあるトラブル対応・コマンド早見表

👉 https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md
