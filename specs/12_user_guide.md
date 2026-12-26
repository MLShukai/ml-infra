# 利用者向けの案内（v2.2）

最終更新: 2026-12-20
置き場所: `#ml-general` にピン留めする。`#ml-readme` の自動同期用サマリーは [`docs/discord-readme.md`](../docs/discord-readme.md) に置き、初めて `/request` した人には DM でリンクを送る（`05_discord_spec.md`）
方針: 1 画面で読み切れる長さにする（手順の詳細は [`docs/user-guide.md`](../docs/user-guide.md) を参照）

______________________________________________________________________

## 🖥️ ML VM の使い方

**1. 最初に 1 回だけ**

- 事前に **Discord のサーバー DM 受信を ON** にし、手元で SSH 公開鍵（`ssh-keygen -t ed25519`）と Tailscale アカウントを用意します。
- `/register` で **ユーザー名・SSH 公開鍵・Tailscale メールアドレス** を登録します。
- 届いた招待から **`ML Infra`** Tailnet に参加し、手元の Tailscale アプリで **`ML Infra` を選択／Switch して接続** します（個人 Tailnet のままだと繋がりません。普段の Tailnet を切り替えずに使いたい場合は [`docs/user-guide.md`](../docs/user-guide.md) の Docker + WireGuard 経由手順も利用できます。鍵の追加・削除は `/key add` / `/key remove` / `/key list`）。

**2. マシン（VM）を作って使う**

- `#ml-status`（または `/status` / `/status mine`）で空いている GPU 枠を確認し、`/request flavor:4060-1 duration:1d` のようにリクエストします（期間は `1h`〜`14d`、省略時は `1d`）。
  - **イメージ選択（`image:`）**:
    - `default`（省略時）: Debian 13 ＋ GPU ドライバ（`nvidia-smi` / `amd-smi`）＋ Docker ＋ `uv` 入り
    - `desktop`: 上に加えてリモートデスクトップ（RDP / Sunshine。一時パスワード再発行は `/desktop <VM名>`）入り
- 空きがあれば数十秒で自分専用の VM が立ち上がり、**固定 IP（`192.168.201.x`〜`203.x`）** と `ssh` コマンドが表示されます（満杯なら先着予約になり、空き次第自動で起動して DM が届きます）。
- VM の中は自分専用の Linux です。**`sudo apt install ...` も Docker も `sudo reboot` も自由に使えます。** ただし電源容量保護のため、各 GPU に設定された電力制限（Power Limit）は変更しないでください（変更が検知された場合は自動で規定値へリセットされ、警告が通知されます）。

**3. 使い終わったら：保存（`shutdown`）・再開（`start`）・複製（`clone`）・破棄（`destroy`）**

- ⏸️ **環境を残して GPU だけ返す**: `/shutdown <VM名>`（期限が来たときも自動で `shutdown` されます）。ディスクも IP アドレスもそのまま残ります。
- ▶️ **続きから再開する**: `/start <VM名> 1d`（マルチ GPU マシンなら `flavor:4090-4` のように枚数を変えて起動することもできます）。
- ⏰ **稼働中に期限を延ばす**: 予約待ちがいなければ `/extend <VM名> 1d` で延長できます。
- 📋 **自分用のベース環境から複製する**: よく使う環境を作った VM を `/shutdown` しておき、`/clone <元VM名> <新VM名>` するとシステム環境（`/`）を丸ごとコピーして新しい実験を始められます。
- ✏️ **VM の名前を変える**: `/rename <VM名> <新VM名>` で自分の VM の名称を変更できます（稼働中・停止中・予約中のいずれも可。固定 IP は変わりません）。
- 🗑️ **いらなくなったら捨てる**: `/destroy <VM名>`（確認ボタンあり。その VM のローカルディスクはすべて消えます。1 人 5 台の上限があるので不要な VM は捨ててください）。

**4. ホーム直下（`~/`）のフォルダとデータの寿命**
ログインして `ls` すると、用途別のフォルダが最初からホーム直下にマウントされています。

- **`~`（システム領域）**: コードやツール用。`shutdown` で残り、`/clone` でコピーされ、`/destroy` で消えます。
- **`~/fast`**（高速追加 SSD があるマシンのみ）: 展開済みの学習データなど高速読み書き用。`shutdown` で残り、`/destroy` で消えます（`/clone` 時はコピーされず空になります）。
- **`~/hdd`**（大容量 HDD があるマシンのみ）: 大きな中間ログや一時保存用。`shutdown` で残り、`/destroy` で消えます（`/clone` 時は空になります）。
- **`~/nas`**: 自分専用の永続フォルダです。**VM を `/destroy` しても残ります**（複数 VM から同時読み書き可）。
- **`~/datasets`**: 全員で共有するデータセット置き場です。誰でも読めて新しく追加もできますが、**変更・削除できるのは置いた本人だけ**です。

詳しい手順（SSH 鍵作成・VSCode・RDP/Sunshine・トラブル対応）は [`docs/user-guide.md`](../docs/user-guide.md) を参照してください。
