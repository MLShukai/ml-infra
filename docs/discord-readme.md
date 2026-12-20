## 🖥️ ML GPU クラスタの使い方

Discord から自分専用の GPU VM を借りて、SSH・VSCode・リモートデスクトップで開発できます。
詳しい手順（SSH 鍵作成・VSCode・RDP/Sunshine・トラブル対応）は GitHub の詳細ガイドを参照してください：
https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md

### 1. 初回のみ（事前準備 & 登録）

1. 手元で SSH 公開鍵を用意し、Tailscale をインストールしてログインします。
2. このサーバーのプライバシー設定で **ダイレクトメッセージ受信を ON** にします。
3. `/register` で **ユーザー名・SSH 公開鍵・Tailscale メールアドレス** を登録します。
4. 届いた招待から ML 専用 Tailnet に参加し、手元の Tailscale アプリで **ML 専用 Tailnet に切り替えて接続** します。

### 2. GPU VM を作って使う

- `#ml-status`（または `/status`）で空きを確認し、`/request flavor:4060-1 duration:1d` で VM を確保します（満杯時は自動予約）。
- 起動すると **固定 IP（`192.168.201.x`〜`203.x`）** が返るので `ssh <ユーザー名>@<固定IP>` で接続します（VM 内は `sudo`・Docker 自由）。
- GUI が必要なときは `image:desktop` を指定します（パスワード再発行は `/desktop`）。

### 3. 使い終わったら

- `/shutdown <VM名>`：環境と固定 IP を残して GPU だけ返却（期限切れ時は自動実行）
- `/start <VM名> 1d`：停止中 VM を再開（マルチ GPU 機は `flavor:` 変更可）
- `/extend <VM名> 1d`：稼働中の期限延長 ／ `/clone`：停止中 VM の複製
- `/destroy <VM名>`：VM とローカルディスクを破棄（上限 5 台。`~/nas` は残ります）

### 4. データの保存場所

- `~`・`~/fast`・`~/hdd`：`/shutdown` で残り、`/destroy` で消えます
- `~/nas`：**自分専用の永続領域（`/destroy` でも残る）**。大事なデータはここへ
- `~/datasets`：全員共有のデータセット置き場（編集・削除は置いた本人のみ）

📖 **詳細ガイド・コマンド一覧・FAQ**：https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md
