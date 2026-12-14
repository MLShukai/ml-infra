# ユーザー管理システム 仕様書（叩き台 v0.10）

最終更新: 2026-12-13
関連: `01_resources.md`（マシン一覧・ネットワーク・タグ）／ `03_package_spec.md`（パッケージ管理）／ `04_status_spec.md`（/status と監視）／ Whiteboard: https://claude.ai/artifact/6fJCqCxV2uYaeMHvcH6ZuB

---

## 1. 目的と範囲

- **目的**: 社内メンバーと外部研究者が、Discord から自分で ML マシンを確保し、安全に使い分けられるようにする
- **範囲**: 利用者登録、SSH 公開鍵の管理、マシン上のアカウント作成、占有と予約、SSH のアクセス制御、NAS 上の個人フォルダ、通知、削除と復元、設定値の管理、ml-gates のバックアップ
- **範囲外**: パッケージ管理（`03_package_spec.md`）、モニタリング、GPU 単位の割り当て、ジョブスケジューラ

## 2. 用語

| 用語 | 意味 |
|---|---|
| 利用者 | Discord ロール `ml-user` を持ち、`/register` を済ませた人 |
| 管理者 | Discord ロール `ml-admin` を持つ人。マシンには占有に関係なくログインできる |
| アカウント | ML マシン上にある、利用者の Linux ユーザー |
| 占有 | 1台のマシンを期限付きで自分専用にすること（`/request`） |
| 占有者 | そのマシンを占有している利用者。管理者を除けば、ログインできるのは占有者だけ |
| 予約 | 占有中のマシンに `/request` したときに入る順番待ち（先着順） |
| 明け渡し | 占有者の期限切れか `/release` のときに、先頭の予約者へ占有を移すこと |
| 削除予定 | `/delete` されてから削除が実行されるまでの期間。ログインはできないが、`/restore` で元に戻せる |

## 3. 全体構成

| コンポーネント | 場所 | 役割 |
|---|---|---|
| mlgate-bot | ml-gates | Discord Bot。コマンドの受付、レジストリの管理、通知、定期処理を担う |
| レジストリ | ml-gates `/var/lib/ml-gates/registry.db`（SQLite） | 利用者、SSH 鍵、アカウント、設定値、イベントを記録する |
| `mlgate` CLI | 各 ML マシン `/usr/local/sbin/mlgate` | 占有状態の操作と、アカウントの作成・削除。ml-gates が SSH 経由で呼ぶ |
| `mlgate-keys` | 各 ML マシン `/usr/local/sbin/mlgate-keys` | sshd の AuthorizedKeysCommand。ログインを許可するかどうかを判定する |
| `mlgate-tick.timer` | 各 ML マシン（systemd timer） | 1分ごとに期限切れと明け渡しを処理する |
| NAS | 192.168.200.11（UGREEN）。各マシンの `/nas` に NFS でマウント | 個人フォルダ、共有データセット、ml-gates のバックアップ |
| 遠隔の共有ディスク | 別拠点のマシン。ml-gates から SFTP（経路は Tailscale）で接続する | ml-gates のバックアップの2つ目の保存先 |
| Tailscale API | クラウド | マシン共有の招待を作成・削除する |

**設計原則**

1. **占有状態の正本はマシン側に置く。** ml-gates が止まっても、ログインの拒否、期限切れ、明け渡しはマシン単独で動き続ける
2. **利用者情報、SSH 鍵、設定値の正本は ml-gates のレジストリに置く。** マシン側にある鍵ファイルと設定ファイルは、その写しにすぎない。レジストリは2か所にバックアップする（§14）
3. **ml-gates からマシンへの操作は、すべて `mlgate` CLI を通す。** どのサブコマンドも冪等にし、再実行しても安全にする
4. **冗長化できる形にしておく。** ただし今は ml-gates 1台で運用する（§15）

## 4. 権限

### Discord

| ロール | できること |
|---|---|
| `ml-user` | `/register` `/key` `/request` `/release`（自分の分）`/desktop`（自分の占有）`/wipe` `/status` `/package request` `/package list` |
| `ml-admin` | 上記すべて。加えて `/delete` `/restore` `/config` `/package add` `/package remove`、パッケージ申請の承認、他人の占有の `/release`、`/maintenance`（提案） |
| ロールなし | Bot のコマンドを一切使えない。レジストリに登録が残っていれば、管理者が `/delete` の対象にできる |

### マシン上のアカウント

| アカウント | 用途 | 権限 |
|---|---|---|
| `gop` | プロビジョニングと保守。ml-gates の SSH 鍵が登録されている（`10_machine_onboarding.md`）。名前は `ml-infra` の設定 `admin_user` で決める | sudo NOPASSWD |
| `mlgate` | ml-gates がコマンドを実行するための専用アカウント | authorized_keys の forced command で、`sudo /usr/local/sbin/mlgate` だけを実行できる |
| 利用者 | 研究作業 | グループ `mlusers`、`docker`、`systemd-journal`。sudo は `reboot` など一部だけ（§8.4。docker グループは実質 root と同じ権限を持つ。§16） |
| 管理者の個人アカウント | 研究作業 | `mlusers` に属し、`/etc/mlgate/admins` にも載る。占有に関係なくログインできる |

## 5. データモデル

### 5.1 レジストリ（ml-gates、SQLite）

```sql
CREATE TABLE users (
  id          INTEGER PRIMARY KEY,
  discord_id  TEXT NOT NULL,
  username    TEXT NOT NULL,
  uid         INTEGER NOT NULL UNIQUE,      -- 再利用しない
  ts_email    TEXT NOT NULL,                -- Tailscale の共有招待の宛先
  is_admin    INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  delete_at   TEXT,                         -- 削除予定日時。NULL なら有効
  deleted     INTEGER NOT NULL DEFAULT 0,   -- 削除を実行したら 1
  deleted_at  TEXT
);
CREATE UNIQUE INDEX users_live_name    ON users(username)   WHERE deleted = 0;
CREATE UNIQUE INDEX users_live_discord ON users(discord_id) WHERE deleted = 0;

CREATE TABLE ssh_keys (
  id           INTEGER PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES users(id),
  key          TEXT NOT NULL,               -- "<type> <base64>"（オプションとコメントは除く）
  comment      TEXT,                        -- 鍵のコメント。一覧や削除のときの名前に使う
  fingerprint  TEXT NOT NULL,               -- SHA256:...
  added_at     TEXT NOT NULL,
  UNIQUE (user_id, fingerprint)
);

CREATE TABLE accounts (                     -- 利用者 × マシン
  user_id      INTEGER NOT NULL REFERENCES users(id),
  machine      TEXT NOT NULL,
  state        TEXT NOT NULL,               -- active | purged（/wipe したら行ごと消す）
  keys_synced  INTEGER NOT NULL DEFAULT 1,  -- 0 なら鍵を配り直す必要がある
  ts_invite_id TEXT,
  created_at   TEXT NOT NULL,
  PRIMARY KEY (user_id, machine)
);

CREATE TABLE machines (
  name            TEXT PRIMARY KEY,
  ip              TEXT NOT NULL,
  ts_device_id    TEXT NOT NULL,
  tags            TEXT NOT NULL,              -- JSON 配列。自動で付くタグと手で付けたタグを合わせたもの
  state           TEXT NOT NULL,              -- onboarding | active | retiring | retired（10_machine_onboarding.md）
  onboard_step    TEXT,                       -- 受け入れ中に、どの手順まで済んだか
  inventory       TEXT,                       -- 受け入れ時に集めたハードウェア情報（JSON）
  enabled         INTEGER NOT NULL DEFAULT 1,
  events_seq      INTEGER NOT NULL DEFAULT 0, -- 取り込み済みのイベント番号
  config_synced   INTEGER NOT NULL DEFAULT 1, -- 0 なら設定値を配り直す必要がある
  packages_synced INTEGER NOT NULL DEFAULT 1  -- 0 ならパッケージの再適用が必要（03_package_spec.md）
);

CREATE TABLE settings (                     -- /config で変える設定値（§10）
  key         TEXT NOT NULL,
  scope       TEXT NOT NULL DEFAULT '*',    -- '*'（全体）| 'tag:<タグ>' | '<マシン名>'
  value       TEXT NOT NULL,
  updated_by  INTEGER REFERENCES users(id),
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (key, scope)
);

CREATE TABLE events (                       -- マシンから集めたイベントと、管理者の操作の監査ログ
  id        INTEGER PRIMARY KEY,
  at        TEXT NOT NULL,
  machine   TEXT,
  seq       INTEGER,                        -- マシン側のイベント番号
  kind      TEXT NOT NULL,
  user_id   INTEGER,
  payload   TEXT,
  notified  INTEGER NOT NULL DEFAULT 0,
  UNIQUE (machine, seq)
);
```

利用者の状態は、次の3つのどれかになる。

| 状態 | 条件 | ログイン | コマンド |
|---|---|---|---|
| 有効 | `delete_at IS NULL` | 占有していれば可 | 可（ロールがあれば） |
| 削除予定 | `delete_at` があり、`deleted = 0` | 不可 | 不可 |
| 削除済み | `deleted = 1` | 不可（アカウントもない） | 不可 |

- `machines` は `01_resources.md` のマシン定義（YAML）から同期する。タグもここで計算する
- `settings` に行がないキーは、既定値（§10）を使う
- パッケージ関連のテーブルは `03_package_spec.md` を参照

### 5.2 マシン側のファイル

| パス | 所有者・権限 | 内容 |
|---|---|---|
| `/etc/mlgate/state.json` | root 644 | 占有状態（下に例を示す） |
| `/etc/mlgate/state.lock` | root 600 | flock 用 |
| `/etc/mlgate/config.json` | root 644 | マシン側で使う設定値（§10）。ml-gates が配る |
| `/etc/mlgate/keys/<user>.pub` | root 644 | 利用者の公開鍵（全部）。削除予定の間は置かない |
| `/etc/mlgate/admins` | root 644 | 管理者のユーザー名（1行に1人） |
| `/etc/mlgate/banner` | root 644 | sshd の Banner。状態が変わるたびに作り直す |
| `/etc/mlgate/storage.json` | root 644 | ホーム直下リンク一覧（`{"volumes": [{"name": "...", "target": "...", "managed_local": true\|false}]}`。NAS 有効時は `nas`・`datasets`（`managed_local: false`）を含み、`storage.volumes` は `managed_local: true` として登録。両方未設定時は `{"volumes": []}`） |
| `/var/lib/mlgate/events.jsonl` | root 644 | イベントログ（連番 `seq` 付き） |

```json
{
  "holder": {"user": "alice", "since": "2026-12-12T03:00:00Z", "expires": "2026-12-13T03:00:00Z", "desktop": false},
  "queue": [
    {"user": "bob", "duration_s": 172800, "requested_at": "2026-12-12T05:00:00Z", "desktop": true}
  ],
  "last_holder": "carol",
  "maintenance": false
}
```

- `last_holder`: 最後に占有していた人。占有者がいないときに動いている Docker コンテナの持ち主とみなす（§7.3）

### 5.3 ID の割り当て

- **UID**: 20000 から連番で振り、**削除後も再利用しない**。上限は 59999
- **GID**: UID と同じ番号で個人グループを作る
- **subuid / subgid**: 割り当てない（コンテナは rootless ではなく、通常の Docker で動かすため）
- **ユーザー名**: `^[a-z][a-z0-9_-]{1,31}$`。`root` `gop` `admin` `mlgate` などの予約語は使えない（管理用アカウントの名前 `admin_user` は自動で予約語に加える）。削除予定の間は、その名前を使えない。削除を実行したあとは同じ名前で再登録できるが、そのときは新しい UID になる

### 5.4 SSH 公開鍵の受け付け条件

- 受け付ける種類: `ssh-ed25519`、`ecdsa-sha2-nistp256/384/521`、`sk-ssh-ed25519@openssh.com`、`sk-ecdsa-sha2-nistp256@openssh.com`、`ssh-rsa`（3072 ビット以上）
- **1回の入力で複数本を登録できる**。1行に1本書く。空行と `#` で始まる行は無視する
- `from=` や `command=` などの先頭オプションが付いた鍵は受け付けない
- ml-gates 上で `ssh-keygen -l -f -` に通して検証し、指紋（SHA256）を計算する
- 結果は1行ごとに返す。条件を満たす行だけを登録し、満たさない行は理由を付けて返す
- 1人あたりの上限は `keys.max_per_user` 本（既定は10本）。同じ鍵（同じ指紋）は二重に登録できない

## 6. コマンド仕様

**共通事項**

- `machine(s)` には、マシン名、`tag:<タグ>`、`tag:a+b`（両方のタグ）、`all` を書ける。カンマで区切ると和集合になる（`01_resources.md` の「対象の指定方法」）。マシン名とタグは補完される
- 複数のマシンを指定したときは、**マシンごとに成否を返す**。1台が失敗しても、ほかのマシンの処理は続ける
- 返信は本人にだけ見える（ephemeral）。後から届く通知は DM で送る。チャンネルごとの出し分けは `05_discord_spec.md`
- 次の人からのコマンドは拒否する: ロールを持たない人、削除予定の人、削除済みの人

### `/register`

- **入力**（モーダル）: ユーザー名、SSH 公開鍵（1本以上。1行に1本）、Tailscale のメールアドレス
- **初回**: 入力を検証し、UID を採番して `users` と `ssh_keys` に登録する。NAS に個人フォルダ `/nas/users/<username>` を作る（§12）。マシン上のアカウントはまだ作らない
- **2回目以降**: メールアドレスだけを更新する。ユーザー名は変えられない。鍵の変更は `/key` で行う
- **エラー**: ユーザー名の形式違反や重複、条件（§5.4）を満たす鍵が1本もない

### `/key add` ／ `/key remove <鍵>` ／ `/key list`

| サブコマンド | 動作 |
|---|---|
| `add` | モーダルに公開鍵を貼り付ける（複数可。1行に1本）。§5.4 の条件で検証し、1行ごとに結果を返す |
| `remove <鍵>` | 補完の候補（鍵のコメントと、指紋の末尾）から選んで削除する。**最後の1本は消せない**（先に新しい鍵を足してもらう） |
| `list` | 登録済みの鍵の一覧を表示する（コメント、種類、指紋、登録日時） |

- `add` と `remove` のあとは、アカウントのある全マシンで `mlgate keys-set` を実行して鍵を配り直す。返信には、マシンごとの反映結果を載せる
- 反映できなかったマシン（停止中など）は `keys_synced = 0` にしておき、定期処理で再試行する
- 鍵を消すと、その鍵での新しいログインはすぐにできなくなる。すでにログインしているセッションは切断しない

### `/request <machine...> [期間] [desktop]`

- **desktop**: `True` にすると、占有の間だけリモートデスクトップ（RDP と Sunshine）を用意する。`remote-desktop` タグの付いたマシンだけで使える（`11_remote_desktop.md`）。予約のときに付けておけば、明け渡しの時点で用意される
- **期間**: `^\d+[hdw]$`。省略時は `request.default_duration`（既定 `1d`）。指定できる範囲は `request.min_duration` から `request.max_duration` まで（既定は `1h` から `14d`）
- マシンごとに、次の準備をしてから `mlgate request <user> <秒数>` を実行する。準備は占有でも予約でも同じように行う
  1. **アカウント**: なければ `mlgate account-create` で作り、鍵を配る（§8.2）
  2. **Tailscale の共有**: そのマシンの招待の一覧から、本人のメールアドレスあての招待を探す（§11）
     - 見つからなければ招待を作り、招待リンクを DM で送る
     - 承認待ちのまま残っていれば、招待をもう一度送り、リンクを DM で送り直す
     - 承認済みなら何もしない
- 返信には、マシンごとに「占有／予約の順番」と、初めて使うマシンかどうか（招待を承認するまで接続できないこと）を載せる

| マシンの状態 | 結果 |
|---|---|
| 空き | 占有する。返信で「すぐ使える」ことと期限を伝える |
| 空き（前の占有者などのプロセスが残っている） | 管理者以外の他人のプロセスを止めてから占有する（§7.3）。止められた人には DM で知らせる。`/status` ではこの状態を「空き（残りあり）」と表示するので、申請する前にわかる |
| 他の人が占有中 | 予約の最後尾に入る。返信で順番を伝え、明け渡しのときに DM で通知する。期間は**明け渡された時点から数える** |
| 自分が占有中 | エラー（**延長はできない**） |
| 自分が予約済み | エラー（今の順番を伝える） |
| メンテナンス中 | エラー |

### `/desktop <machine...> on|off`

- 占有中のマシンで、リモートデスクトップを付けたり外したりする。使えるのは占有者（管理者は他人の占有にも）。詳細は `11_remote_desktop.md` §3.1
- `off` は確認ボタンを出す。止まるのはデスクトップのセッションだけで、SSH のジョブとコンテナは止めない

### `/release <machine...>`

| 実行した人の立場 | 動作 |
|---|---|
| 占有者（または管理者） | 予約があれば明け渡す（§7）。なければ空きにする |
| 予約者 | 自分の予約を取り消す |
| どちらでもない | 何もせず成功を返す（冪等） |

### `/wipe <machine...>`

- そのマシンから自分を消す。確認ボタンを押したあと、マシンごとに次の順で行う
  1. 自分が占有していれば解放する（予約者がいれば明け渡す）。自分の予約も取り消す
  2. 自分のプロセスを止める（§7.3）
  3. アカウントとホームディレクトリを消す（`mlgate wipe`）
  4. そのマシンの Tailscale の共有を外す（§11）
- 占有していないマシンでも実行できる（期限切れのあとに残ったジョブやファイルを片付ける用途）
- あとでまた `/request` すれば、アカウントと共有は作り直される（招待の承認もやり直しになる）
- `managed_local: true` のマシン固有ボリューム（`/mnt/<name>/users/<user>`）はホームと一緒に消すが、`managed_local: false` の共有 NAS（`/nas/users/<user>`・`/nas/datasets`）は消さない（全マシン共通のため。ホーム内の `~/nas`・`~/datasets` シンボリックリンクだけが消える）

### `/status [machine]`

- 一覧表示と詳細表示がある。`tag:...` や `mine` で絞り込める。詳細は `04_status_spec.md`

### `/delete <user> [日数]`（管理者のみ）

削除は「予定の登録」と「実行」の2段階で行う。実行までに `/restore` すれば、そのまま元に戻る。

**予定の登録**（確認ボタンのあと、すぐに行う）

1. `delete_at` に「今＋日数」を入れる（日数を省略したら `delete.grace_days`。既定は30日）
2. 全マシンで `mlgate account-disable <user>` を実行する
   - 鍵ファイルを外して、ログインできなくする
   - 占有を外す（予約があれば明け渡す）。その人の予約も取り消す
   - **プロセスをすぐに止める**
   - アカウントとホームは残す
3. 管理者チャンネルに、削除予定日時と `/restore` の案内を投稿する

**実行**（`delete_at` を過ぎたら、ml-gates の定期処理が行う）

1. `deleted = 1` にし、`deleted_at` を記録する
2. 全マシンで `mlgate account-purge <user>` を実行し、アカウントとホームを消す
3. NAS の `/nas/users/<username>` を消す
4. Tailscale の招待と共有を消す（§11）
5. `ssh_keys` からその利用者の鍵を消す
- 失敗したマシンは、次の定期処理で再試行する（`accounts.state` が `purged` になるまで）

### `/restore <user>`（管理者のみ）

- 対象は削除予定の利用者だけ（`delete_at` があり、`deleted = 0`）
- `delete_at` を NULL に戻し、全マシンで `mlgate account-enable <user>` を実行して鍵を配り直す
- 外れた占有と、取り消された予約は戻らない

### `/config list [scope]` ／ `/config set <key> <value> [scope]` ／ `/config reset <key> [scope]`（管理者のみ）

- 設定値の一覧・変更・既定値への戻しを行う。`scope` には全体（省略）、`tag:<タグ>`、マシン名を指定できる
- 詳しい動作は §10

### `/maintenance <machine> on|off`（管理者、提案）

- `on` の間は新しい占有も予約もできず、ログインできるのは管理者だけになる。ドライバの更新などに使う

### `/package request` ／ `add` ／ `remove` ／ `list`

- パッケージの申請（全員）、承認なしの追加と全マシンからの削除（管理者のみ）、一覧。詳細は `03_package_spec.md`

## 7. 占有と予約

### 7.1 状態遷移（マシン1台ごと）

| 現在の状態 | きっかけ | 次の状態 | 処理 |
|---|---|---|---|
| 空き | `/request` | 占有中 | 返信で「すぐ使える」と伝える。管理者以外の他人のプロセスが残っていれば止め、その人に通知する |
| 占有中 | 期限切れ / `/release` | 空き | **プロセスは止めない** |
| 占有中 | 他の人の `/request` | 占有中＋予約あり | 予約は先着順に並ぶ |
| 占有中＋予約あり | 期限切れ / `/release` | 占有中（先頭の予約者） | 前の占有者のプロセスを止め、予約者の期限を「今＋予約時の期間」にして、両者に通知する |
| 占有中（予約の有無を問わない） | 占有者が `/delete` される | 空き、または次の予約者が占有 | 占有者のプロセスを止める |

### 7.2 tick（マシン側、1分ごと）

```
flock state.lock:
  if holder and now >= holder.expires:
      if queue:   handover()             # プロセス停止 → 先頭の予約者を占有者に → handover イベント
      else:       holder = null          # expired イベント（プロセスは止めない）
  if holder and 期限まで notify.expiring_before を切った and 未通知:   # expiring イベント（提案）
  バナーを作り直す
```

- `/release` と `/delete` の処理からも、同じ handover を直接呼ぶ

### 7.3 プロセスの停止

1. **その人のプロセス**: `systemctl stop user-<uid>.slice`（ログインセッション、tmux、nohup などのプロセスを cgroup ごとまとめて止める。SIGTERM のあと `kill.term_grace` 待っても残っていれば SIGKILL）
2. **Docker コンテナ**: `mlgate.keep=true` ラベルの付いていないコンテナを、すべて `docker stop -t <kill.term_grace>` で止める（止めたコンテナは消さない）

- Docker はコンテナを誰が起動したかを記録しない。そのため、コンテナの持ち主は「そのマシンの占有者（占有者がいなければ最後の占有者）」とみなす。マシンを1人で占有する方式なので、この見なしで足りる
- 管理者のプロセスは止めない。管理者やシステムが使うコンテナ（exporter など）には `mlgate.keep=true` ラベルを付けておく

### 7.4 通知（DM）

| イベント | 宛先 | 内容 |
|---|---|---|
| `handover` | 新しい占有者 | 使えるようになったこと、期限、ssh コマンド |
| `handover` | 前の占有者 | 期限切れ（または release）で明け渡し、プロセスを止めたこと |
| `expired` | 前の占有者 | 期限が切れたこと（プロセスは動いたまま。再ログインには `/request` が必要） |
| `booked` | 今の占有者 | 予約が入ったこと（期限が来るとプロセスが止まる）（提案） |
| `expiring` | 占有者 | 期限の `notify.expiring_before` 前。予約があれば「期限でプロセスが止まる」と添える（提案） |
| `leftover_killed` | 止められた人 | 空きマシンが別の人に占有されたため、残っていたプロセスを止めたこと |
| `delete_scheduled` | 管理者チャンネル | 削除予定日時と `/restore` の案内 |
| `config_changed` | 管理者チャンネル | 誰が、どの設定値を、何から何に変えたか |
| `BackupStale`（Alertmanager） | `#ml-alerts` | 最新のバックアップが古すぎること（§14） |

- ml-gates は1分ごとに各マシンで `mlgate events --since <machines.events_seq>` を実行し、未通知のイベントを送る。`(machine, seq)` の組で重複を防ぐ

## 8. マシン側の実装

### 8.1 sshd（`/etc/ssh/sshd_config.d/50-mlgate.conf`）

```
Banner /etc/mlgate/banner
PasswordAuthentication no
KbdInteractiveAuthentication no

Match Group mlusers
    AuthorizedKeysFile none
    AuthorizedKeysCommand /usr/local/sbin/mlgate-keys %u
    AuthorizedKeysCommandUser nobody
```

`mlgate-keys <user>` の判定:

```
if 鍵ファイルがない:                                                    → 何も返さない（削除予定の人を含む）
elif user in admins:                                                   → 鍵を返す
elif not maintenance and holder.user == user and now < holder.expires:  → 鍵を返す
else:                                                                  → 何も返さない（拒否を syslog に記録）
```

- 鍵認証の段階で拒否するので、シェル、scp、ポートフォワーディング、VSCode Remote のどれも通らない
- 拒否の理由は Banner に出す（例: `占有中: @alice（12/13 12:00 まで）／予約 1件`）
- `AuthorizedKeysCommand` のファイルとその親ディレクトリは、root 所有で、他のユーザーが書き込めない状態にする

### 8.2 `mlgate` CLI（root で実行。出力は JSON。すべて冪等）

| サブコマンド | 処理 |
|---|---|
| `account-create <user> <uid>`（鍵は stdin） | 下のコマンド列を実行し、鍵ファイルを置く。`/etc/mlgate/storage.json` に従い `~<user>/<name>` シンボリックリンク（`managed_local: true` の場合は `<target>` の `0700` 作成を含む）を冪等に作る |
| `keys-set <user>`（鍵は stdin） | `/etc/mlgate/keys/<user>.pub` を丸ごと置き換える |
| `account-disable <user>` | 鍵ファイルを外し、占有と予約を解除して、プロセスを止める |
| `account-enable <user>`（鍵は stdin） | 鍵ファイルを戻す（`/restore` 用） |
| `account-purge <user>` | プロセスを止め、`userdel -r <user>` を実行し、鍵ファイルと `/etc/mlgate/storage.json` の `managed_local: true` の実体ディレクトリを消す（`managed_local: false` は残す） |
| `accounts` | マシン上の `mlusers` のアカウント（ユーザー名と UID）の一覧。復旧後の突き合わせに使う（§14） |
| `config-set`（JSON は stdin） | `/etc/mlgate/config.json` を置き換える |
| `request <user> <seconds>` | §6 の表のとおり |
| `release <user> [--admin]` | §6 の表のとおり |
| `wipe <user>` | 占有と予約を外し（予約者がいれば明け渡す）、プロセスを止め、`userdel -r <user>` を実行して鍵ファイルと `/etc/mlgate/storage.json` の `managed_local: true` の実体ディレクトリを消す（`managed_local: false` は残す）。本人が占有者か `last_holder` なら、Docker コンテナも止める |
| `tick` | §7.2。あわせて、占有状態・GPU・プロセスの持ち主を `mlgate.prom` に書き出す（`04_status_spec.md` §3） |
| `events --since <seq>` | イベントの差分を返す。ml-gates が1分ごとに呼ぶ（マシンの状態は Prometheus で集める。`04_status_spec.md`） |
| `maintenance on\|off` | メンテナンスの切り替え |
| `desktop on\|off <user>` | 占有者のリモートデスクトップの切り替え（`11_remote_desktop.md` §4.2）。`on` のときは接続用のパスワードを返す |
| `pkg-check <name>` ／ `pkg-apply` | パッケージの確認と反映（`03_package_spec.md` §5） |

`account-create` の中身:

```
groupadd -g $UID $USER
useradd -u $UID -g $UID -G mlusers,docker,systemd-journal[,render,video] -m -s /bin/bash $USER
passwd -l $USER
```

- `render` と `video` には、AMD GPU のマシンでだけ入れる
- Debian 標準の `useradd` を使う（systemd の userdb は使わない。`08_core_tools.md`）
- `/etc/mlgate/storage.json` にエントリがある場合は、`{user}` をユーザー名に展開した `<target>` に対してホーム直下のシンボリックリンク `/home/<user>/<name> -> <target>`（`os.lchown` で `<uid>:<uid>` 所有）を冪等に作成する（同名の非シンボリックファイル／ディレクトリがある場合は上書きせず失敗させ、別先を指すシンボリックリンクは貼り直す）
  - `managed_local: true`（マシン固有 `storage.volumes`）: `<target>` ディレクトリ（所有者 `<uid>:<uid>`、モード `0700`）も作成・権限設定してからリンクを張る
  - `managed_local: false`（共有 NAS の `~/nas` → `/nas/users/<user>`、`~/datasets` → `/nas/datasets`）: リンク先 `<target>` の作成・`stat`・`chown` は一切行わず、シンボリックリンクだけを作成する（NFS `root_squash` での権限エラーや未マウント automount への不要なアクセスを防ぐため）
- `wipe` および `account-purge` では、`userdel -r <user>`（これにより `/home/<user>` とその中の `~/nas`・`~/datasets`・`~/<name>` シンボリックリンクは削除される）に加えて、`/etc/mlgate/storage.json` のうち `managed_local: true` のエントリだけ `<target>` が親ディレクトリ直下であることを確認したうえで削除する（アカウントが既に消えていても孤立したローカルボリューム側ディレクトリを冪等に片付ける）。`managed_local: false` の共有 NAS 領域（`/nas/users/<user>`・`/nas/datasets`）は一切削除しない
- エージェントの自動更新中の互換性のため、`agent/` 側は旧形式の `{"name": "...", "base_dir": "/mnt/.../users"}` も `target = "<base_dir>/{user}", managed_local = true` として読み取れるようにする

### 8.3 マシン共通のセットアップ（構成管理で入れる）

- Docker（公式リポジトリの Docker Engine）。データの置き場（data-root）はローカルディスクにする
- NVIDIA のマシン: nvidia-container-toolkit を入れ、`nvidia-ctk runtime configure --runtime=docker` を実行する。利用者は `docker run --gpus all ...` で GPU を使う
- AMD のマシン: `--device /dev/kfd --device /dev/dri` で GPU を渡す
- Docker の操作（`/var/run/docker.sock` への接続）を auditd で記録する（誰が docker を使ったかを後から追えるようにする。提案）
- `mlgate`、`mlgate-keys`、`mlgate-tick.timer`、sshd の設定を配置する
- NAS を `/nas` にマウントする（NFSv3、root_squash。§12）
- `prometheus-node-exporter`（textfile collector を有効にする）
- NTP（systemd-timesyncd）を有効にする。期限はマシンの時計で判定するので必須
- ホームは原則として OS ディスクに置く。NAS 有効マシンでは `~/nas` と `~/datasets` のリンクを自動作成し、マシン定義に `storage.home`（サブ SSD）や `storage.volumes`（追加 HDD/SSD）がある場合は、受け入れ時にフォーマット・UUID マウント・`/home` 移行を構成し、各ボリュームの個人領域を `~/<name>` で参照できるようにする（`01_resources.md`、`10_machine_onboarding.md`）
- 利用者の sudoers（§8.4）。ジャーナルの永続化（`Storage=persistent`）
- NVIDIA のマシン: `options nvidia NVreg_RestrictProfilingToAdminUsers=0` を入れ、利用者が root なしで Nsight Compute などの GPU プロファイラを使えるようにする

### 8.4 利用者の sudo

利用者は、Tailscale で SSH したら、普通の Linux マシンと同じように使えるようにする。覚えることを増やさないため、独自のコマンドは作らず、普通の書き方の sudo を必要なものだけ許す。

```
# /etc/sudoers.d/mlusers
%mlusers ALL=(root) NOPASSWD: /usr/sbin/reboot ""
%mlusers ALL=(root) NOPASSWD: /usr/bin/systemctl restart docker
%mlusers ALL=(root) NOPASSWD: /usr/bin/chown ^-R [a-z][a-z0-9_-]* /home/[a-z][a-z0-9_-]*(/([^/.]|\.[^/.]|\.\.[^/])[^/]*)*$
```

| 利用者が打つコマンド | 使う場面 |
|---|---|
| `sudo reboot` | GPU が固まった、ドライバがおかしい |
| `sudo systemctl restart docker` | Docker や NVIDIA のランタイムがおかしい（`mlgate.keep=true` のものも含め、すべてのコンテナが止まる） |
| `sudo chown -R $USER <パス>` | コンテナが root で書いたファイルを消せない。対象はホームの下だけで、`~/...` かフルパスで書く（相対パスは通らない） |

- 占有者しか SSH でログインできないので、sudo を使えるのも占有者だけになる
- sudo の実行はジャーナルに残る（ジャーナルは永続化する）。マシンが再起動から戻ると、`mlgate tick` が前回の起動のジャーナルから「誰が `sudo reboot` したか」を読んで `reboot` イベントにし、ml-gates が `#ml-activity` に投稿する
- 再起動の前に ml-gates へ知らせる手段はないので、起動に5分以上かかると `MachineDown` のアラートが出る。そのときも、戻ったあとの `reboot` イベントで理由がわかる
- `chown` の正規表現は、`.` や `..` を含むパスと、ホームの外を受け付けない（`.cache` のような名前は通す）。ただし、他人のホームの指定や、途中のシンボリックリンクを使った抜け道は防ぎきれない。docker グループを持つ利用者は元から実質 root なので、取り決め（§16）で扱う
- sudoers の正規表現は sudo 1.9.10 以降の機能（Debian 13 の sudo で使える）

sudo を使わずに済ませるもの:

| 困りごと | 対応 |
|---|---|
| NAS が固まった（stale file handle） | `mlgate tick` が `/nas` を確かめ、応答しなければ自動でマウントし直す |
| カーネルのログ（GPU の Xid エラー、OOM）を見たい | `systemd-journal` グループに入れる。`journalctl -k` で読める |
| GPU プロファイラ（Nsight Compute など）を使いたい | §8.3 のカーネルモジュールの設定で、root なしで使える |
| GPU を1枚だけ戻したい | 用意しない。`sudo reboot` で戻す |

sudo で許さないもの:

| 操作 | 理由 |
|---|---|
| 電源断（`poweroff`） | 遠隔で電源を入れ直せない |
| `apt` | `/package` で申請する（`03_package_spec.md`）。インストール時のスクリプトは root で動く |
| GPU の設定（電力上限、クロック、persistence mode、MIG） | 次の利用者にも影響する。管理者が構成管理で決める |
| そのほかの `systemctl`、`mount`、他人のプロセスの停止 | 前の利用者のプロセスは、占有時に `mlgate` が止める |

### 8.5 起動したときの復旧

- `mlgate-boot.service`（起動のたびに1回動く）が `state.json` を読み、マシンの状態を占有の状態に合わせ直す
  - 占有者がいて `desktop: true` なら、デスクトップを自動で立ち上げ直す（自動ログイン、ポート、新しいパスワード）。新しい接続情報は、イベント経由で DM に届く
  - 立ち上げ直せなかったときは、占有者に「`/desktop on` をもう一度実行してください」と DM で知らせる
  - バナーを作り直す。`sudo reboot` した人の記録（§8.4）もここで拾う

### 8.6 OS の更新と、空いているときの再起動

- セキュリティ更新は unattended-upgrades で自動で入れる（カーネルを含む。NVIDIA ドライバは除く。`10_machine_onboarding.md` §5.1）。カーネルの更新では、DKMS が新しいカーネル用の NVIDIA モジュールを作るので、再起動するまでは今のまま動く
- 再起動が必要になると `/run/reboot-required` ができる。`mlgate tick` は、次の条件がすべてそろったときにだけ再起動する
  - 占有者も予約者もいない
  - 利用者のプロセスと、`mlgate.keep` のないコンテナが残っていない
  - メンテナンス中ではない
- 再起動するときは `reboot` イベント（理由: 更新）を記録し、`#ml-admin` に出す
- 利用者がいるあいだは、何日でも待つ。待っている日数は `/status` の詳細に出す（再起動待ちが長いマシンを管理者が見つけられるように）

## 9. ml-gates 側の実装

- Python 3.12（uv）、discord.py（app_commands）、asyncssh、httpx、標準の sqlite3。型チェックは pyright strict
- マシンへは `mlgate@<ip>` で接続する。authorized_keys の forced command で、`sudo /usr/local/sbin/mlgate` だけを実行させる
- NAS は管理用の設定で `/nas-admin` にマウントし、個人フォルダの作成と削除、バックアップに使う（§12、§14）
- 定期処理
  - 1分ごと: 各マシンのイベントを集めて通知する
  - 1時間ごと: `delete_at` を過ぎた利用者の削除を実行する。`keys_synced = 0` のアカウントには鍵を、`config_synced = 0` のマシンには設定値を配り直し、`packages_synced = 0` のマシンにはパッケージを再適用する。前回失敗した処理を再試行する
  - 1時間ごと: バックアップ（§14）
- 秘密情報は `/etc/ml-gates/env`（パーミッション 600）に置く。中身は Discord のトークンと Tailscale の認証情報
- 管理者の操作（`/delete`、`/restore`、`/config`、`/package` の承認・追加・削除、他人の占有の `/release`、`/maintenance`）は `events` に記録し、管理者チャンネルにも投稿する

## 10. 設定値（`/config`）

### 10.1 設定項目

| キー | 既定値 | 意味 | 使う場所 | 上書きできる範囲 |
|---|---|---|---|---|
| `request.default_duration` | `1d` | `/request` で期間を省略したときの期間 | ml-gates | タグ・マシン |
| `request.min_duration` | `1h` | 指定できる期間の下限 | ml-gates | タグ・マシン |
| `request.max_duration` | `14d` | 指定できる期間の上限 | ml-gates | タグ・マシン |
| `delete.grace_days` | `30` | `/delete` から削除を実行するまでの日数 | ml-gates | 全体のみ |
| `keys.max_per_user` | `10` | 1人が登録できる鍵の本数 | ml-gates | 全体のみ |
| `notify.expiring_before` | `1h` | 期限前の通知のタイミング（`0` で通知しない） | マシン | タグ・マシン |
| `kill.term_grace` | `10s` | プロセス停止で SIGTERM を送ってから SIGKILL までの待ち時間 | マシン | タグ・マシン |

- アラートのしきい値（応答なし、ディスク使用率、GPU 温度、バックアップの古さ）は `/config` では扱わず、git のアラートルールで管理する（`04_status_spec.md` §7）。変更の履歴を git で追えるようにするため

### 10.2 スコープ（上書き）

- 値を探す順番: **マシン名 → タグ → 全体 → 既定値**。最初に見つかった値を使う
- 1台のマシンに、同じキーのタグ上書きが2つ以上当てはまってはいけない。`/config set` で矛盾が生じる場合は拒否し、どのマシンでどのタグがぶつかるかを返す（タグを付け替えて矛盾が生じたときは、管理者チャンネルに警告し、全体の値を使う）
- 範囲の検証（`min ≤ default ≤ max`）は、マシンごとに解決した値で行う
- 複数のマシンへの `/request` では、マシンごとに解決した値で期間を検証する

### 10.3 コマンドの動作

| サブコマンド | 動作 |
|---|---|
| `list [scope]` | 全キーについて、今の値・既定値・最終更新者を表示する。`scope` にマシン名を指定すると、そのマシンで最終的に使われる値と、その値がどこから来たかを表示する |
| `set <key> <value> [scope]` | キーは補完で選ぶ。「全体のみ」のキーに `scope` を付けたらエラーにする。値は型と範囲を検証する（期間は `^\d+[mhdw]$`、数値は正の整数、`request.min_duration ≤ request.default_duration ≤ request.max_duration` を満たすこと） |
| `reset <key> [scope]` | `settings` からその行を消す（上書きをやめて、一つ上の範囲の値に戻す） |

- 変更は `events` に記録し、管理者チャンネルに投稿する（`config_changed`）
- 「使う場所」がマシンのキーを変えたときは、影響するマシンで `mlgate config-set` を実行し、そのマシンで解決した値を配る。反映できなかったマシンは `config_synced = 0` にして、定期処理で再試行する。`/etc/mlgate/config.json` が読めない場合、マシンは既定値で動く
- **変更は、それ以降の操作にだけ効く。** すでに占有中の人や予約済みの人の期間、登録済みの削除予定日時、登録済みの鍵の本数は変わらない

## 11. Tailscale 連携

- ML マシンは**タグを付けず、管理者ユーザーの所有**として tailnet に参加させ、キーの期限切れを無効にする（タグ付きのマシンは共有できないため）
- `/request` のとき、マシンごとに次を確認する（§6）
  - `GET /api/v2/device/{deviceId}/device-invites` で招待の一覧を取り、本人のメールアドレスあての招待を探す
  - なければ `POST /api/v2/device/{deviceId}/device-invites` にボディ `[{"multiUse": false, "allowExitNode": false, "email": "<ts_email>"}]` を送り、返ってきた `inviteUrl` を DM で送る
  - 承認待ちのまま残っていれば `POST /api/v2/device-invites/{id}/resend` で送り直し、リンクも DM で送り直す
  - 承認済みなら何もしない
- `/register` でメールアドレスを変えたとき: 古いアドレスあての招待をすべて消す。新しいアドレスへの招待は、次に `/request` したときに作る
- 削除予定の間は共有を残す（マシン側でログインを拒否しているので問題ない。`/restore` したらそのまま使える）
- **共有の取り消し**（`/wipe` ではそのマシンの分、削除の実行では全マシンの分）
  1. Bot が `DELETE /api/v2/device-invites/{id}` で招待を消す
  2. Bot が `#ml-admin` に「取り消す共有」（利用者、メールアドレス、マシン）を投稿する
  3. 管理者が管理コンソールで、その共有を revoke する（共有先のユーザーはコンソールの共有一覧に出る）。済んだら投稿の［済み］ボタンを押す
  - 招待の削除だけで承認済みの共有も外れることが M4 で確かめられたら、手順 2〜3 は省く
- 共有を取り消す前でも、マシン側でアカウントと鍵が消えているのでログインはできない。取り消しが遅れても、SSH で入られることはない
- 認証情報には、期限のない OAuth クライアントを使うことを推奨する（必要なスコープは要確認）

## 12. NAS（UGREEN）

| パス | 所有者・権限 | 用途 |
|---|---|---|
| `/nas/users/<username>` | 本人の UID、`700` | 個人フォルダ。本人以外は読めない |
| `/nas/datasets` | root:`mlusers`、`3775`（setgid と sticky） | 共有データセット。全員が追加・閲覧できるが、他人のファイルは消せない |
| `/nas-admin/backup/ml-gates` | root、`700`（ml-gates からだけマウント） | ml-gates のバックアップ（§14） |

- **個人フォルダ**: `/register` のときに作り、削除を実行するときに消す。削除予定の間は残す
- **データセット**: sticky ビットにより、ファイルを消したり名前を変えたりできるのは、置いた本人（と root）だけになる。他人のファイルは読めるが、変えられない（umask `022` が前提）
- **プロトコル**: NFSv3 を使う。ML 用の領域は NFS 専用の共有フォルダに置き、SMB では公開しない（同じフォルダを SMB と NFS の両方で公開すると、所有者と権限がずれるため）。社内の PC からデータを出し入れする場合は、別の共有フォルダを SMB で出す
- **NAS 側の NFS ルール**（同じ共有フォルダに2つ作る）

  | 接続元 | 権限 | squash |
  |---|---|---|
  | `192.168.200.0/24` | 読み書き | root_squash |
  | `192.168.200.2`（ml-gates） | 読み書き | no_root_squash |

  - 接続元ごとに squash を分けられることは、実機で確かめた（2026-12-13、`06_investigations.md` #3）
  - NFS（sec=sys）は接続元が名乗る UID をそのまま信じるので、接続元は ML のセグメントに限る
- **マウント**
  - ML マシン: `root_squash` でマウントする。root として動くコンテナが NAS に書こうとすると拒否されるか、`nobody` の持ち物になり、個人フォルダには書けない。NAS に書くときは `docker run --user "$(id -u):$(id -g)"` で自分の UID として動かす（利用者向けの案内に書く）
  - ml-gates: `no_root_squash` の設定で `/nas-admin` にマウントし、個人フォルダの作成（`chown`）・削除と、バックアップに使う
  - fstab の例: `192.168.200.11:/volume1/<共有> /nas nfs vers=3,nconnect=8,hard,_netdev,nofail,x-systemd.automount 0 0`
- NFS は UID をそのまま信用する。docker を使える利用者は、コンテナを他人の UID で動かせば、NAS 上の他人の個人フォルダにも触れられる。これは §16 の信頼の前提のもとで許容する

## 13. 障害時の動作

| 状況 | 動作 |
|---|---|
| ml-gates が停止 | ログインの可否、期限切れ、明け渡しはマシン単独で動き続ける。コマンドと通知は止まる。復帰後に、未通知のイベントをまとめて送り、予定日時を過ぎた削除も実行する |
| ml-gates が壊れた（SD カードの故障など） | バックアップから、新しい機体に復旧する（§14） |
| マシンが停止・応答なし | そのマシンへのコマンドは失敗として返す。ほかのマシンには影響しない。鍵・設定値の配布と削除は、定期処理で再試行する |
| `state.json` が壊れた | 読み込むときに検証し、壊れていれば「空き」として扱い、管理者に通知する |
| 時刻のずれ | 全マシンで NTP を必須にする |

## 14. バックアップと復旧（ml-gates）

### 14.1 対象

| 対象 | 方法 |
|---|---|
| `registry.db` | `sqlite3 registry.db ".backup /var/lib/ml-gates/snapshot/registry.db"` で整合性のあるコピーを作ってから送る |
| `/etc/ml-gates/`（env、設定、マシン定義） | そのまま送る（秘密情報を含むので、暗号化が前提） |
| ml-gates の SSH 鍵（`mlgate` アカウント用と、遠隔ディスクの SFTP 用） | そのまま送る。これがあれば、復旧後に各マシンと遠隔ディスクの設定を変えずに済む |

- 対象外: 占有状態（マシン側にあるため）、各マシンのホーム、NAS 上のデータ

### 14.2 方法

- **restic** を使う（暗号化、重複排除、世代管理ができる）
- 保存先は2か所。どちらにも同じタイミングで送る
  1. NAS の `/nas-admin/backup/ml-gates`（同じ LAN 内にあり、すぐ復旧できる）
  2. 別拠点のマシンの共有ディスク（火災や盗難への備え）。**SFTP** でつなぐ。マウントはせず、restic の SFTP リポジトリ（`sftp:<user>@<host>:<path>/ml-gates-backup`）として直接書き込む。経路は Tailscale
     - SFTP にはバックアップ専用の SSH 鍵を使う（`mlgate` 用の鍵とは分ける）
     - 相手側では、そのアカウントを SFTP だけに制限する（`ForceCommand internal-sftp`、可能なら `ChrootDirectory`。提案）
     - 接続先の情報（`<user>@<host>:<path>`）は `/etc/ml-gates/` の設定に書く
- systemd timer で1時間ごとに実行する。利用者・鍵・設定値が変わったときは、その5分後にも実行する（失うデータを最小にするため）
- 世代の保持: `restic forget --keep-hourly 48 --keep-daily 30 --keep-weekly 12 --prune`（保存先ごとに実行する）
- どちらか一方の保存先に失敗しても、もう一方への送信は続ける
- **restic のパスワードと、SFTP 用の SSH 鍵は ml-gates の外にも保管する**（管理者のパスワードマネージャーなど）。パスワードがないと復旧できない。SFTP の鍵がないと、ml-gates と NAS が両方失われたときに遠隔ディスクから取り出せない
- 監視: バックアップのジョブは、保存先ごとに最後に成功した時刻を node_exporter の textfile に書き出す。古くなったら Alertmanager が `#ml-alerts` に通知する（`04_status_spec.md` §7 の `BackupStale`）

### 14.3 復旧手順

1. 新しい機体に OS と ml-gates を入れる（構成管理）
2. NAS か遠隔ディスクの、新しいほうのリポジトリから `restic restore` で `/etc/ml-gates/`、SSH 鍵、`registry.db` を戻す（遠隔ディスクから戻すときは、外に保管した SFTP 用の鍵を使う）
3. IP を 192.168.200.2 にする。SSH 鍵も戻っているので、各マシンの設定は変えなくてよい
4. **起動する前に突き合わせる**: 全マシンで `mlgate accounts` を実行し、レジストリにないアカウントがないかを確認する。最後のバックアップより後に登録した人は、アカウントがマシン側にだけ残っていることがあるため
   - UID の採番は、見つかった UID の最大値より後から再開する（UID の重複を防ぐ）
   - レジストリにないアカウントは管理者に一覧で知らせる。管理者がアカウントを消すか、本人に `/register` し直してもらう
5. Bot を起動する。イベントは `events_seq` から取り込み直す（同じ通知が一部もう一度送られることはある）

- 復旧の手順は、年に1回程度、予備の Raspberry Pi で試しておく（提案）

## 15. 冗長化（今は実装しない）

- 冗長化に備えて、次の点を守っておく
  - 占有状態はマシン側に置き、操作は flock で排他する。ml-gates が複数台になっても、状態は食い違わない
  - レジストリは SQLite のファイル1つにまとめる。バックアップ（§14）を、そのまま引き継ぎに使える
- 将来は、Bot と定期処理を active/standby の構成で動かす（同時に動くのは1台だけ）。standby はバックアップから引き継ぐ

## 16. セキュリティ

- **信頼の前提**: 利用者は、身元のわかる研究チームのメンバーに限る。docker グループに入るので、利用者は実質的にそのマシンの root 権限を持つ。この仕組みは利用者の善意を前提にした「取り決め」であり、悪意のある利用者を技術的に防ぐものではない。問題が起きたら、記録をもとに管理者が対応する
- 記録: `events`（Bot の操作）、sshd のログ（誰がいつログインしたか）、auditd による docker の操作記録（提案）
- 利用者の sudo は `reboot` など、決まった形のコマンドだけ（§8.4）。パスワードではログインできない
- `AuthorizedKeysFile none` にして、利用者が自分で authorized_keys を置いても効かないようにする（docker を使えば回避はできるが、それは取り決め違反として扱う）
- ml-gates の操作用の鍵は、`mlgate` アカウント（forced command）でしか使えない
- 各マシンの管理用アカウント `gop`（sudo NOPASSWD）には ml-gates の鍵が登録されている。構成管理と新しいマシンの受け入れに使う。ml-gates が乗っ取られると全マシンの root を取られるので、ml-gates の守りを最優先にする（SSH は鍵認証だけ、外から直接到達できない場所に置く、OS とパッケージを常に更新する）。日常の操作（占有、アカウント作成など）は、権限を絞った `mlgate` アカウントで行う
- 外部の研究者がたどり着けるのは、Tailscale で共有されたマシンだけ。共有されたマシンは隔離されるので、そこから利用者の tailnet 側へは接続できない
- NAS は、個人フォルダを `700`、データセットを sticky 付きにする（§12）。NFS の接続元は ML のセグメントに限り、no_root_squash は ml-gates だけに許す
- バックアップは restic で暗号化し、パスワードは ml-gates の外にも保管する（§14）。遠隔ディスクの SFTP アカウントは、バックアップ専用の鍵で SFTP だけに絞る

## 17. 実装の順序

1. **M1**: マシン側（`mlgate`、`mlgate-keys`、sshd、tick）を1台に入れ、手動で動作を確かめる
2. **M2**: ml-gates の Bot に `/register` `/key` `/request` `/release` `/status` `/config` を実装する。NAS の個人フォルダの作成とバックアップもここで入れる
3. **M3**: 予約、イベントの収集、DM 通知
4. **M4**: Tailscale の招待の自動化
5. **M5**: `/wipe` `/delete` `/restore`、削除の実行
6. **M6**: `/status` の GPU 情報、`/maintenance`、`/package`（`03_package_spec.md`）

## 18. 決定ログ

- Tailscale のサブネット案は不採用。マシンごとに共有する
- ロールを持つ人には自動でユーザーを発行する。発行したユーザーは、削除するまで残る
- ログインには占有が必須。占有は1台単位。GPU は使用状況を見えるようにするだけ
- 占有期間は既定1日、最大2週間。延長はできない
- 予約は先着順で、期間は明け渡された時点から数える
- 期限切れではプロセスを止めない。予約者がいるときだけ止めて明け渡す
- `/use` は `/request` に統合する。`/request` のときに、そのマシンのアカウントと Tailscale の共有（本人のメールアドレスあて）がなければ作る
- コンテナは使い慣れた Docker（rootful）を主にする。利用者は docker グループに入り、実質 root を持つ。利用者を身元のわかる研究チームに限り、善意を前提にして、問題が起きたら記録をもとに対応する（rootless podman と subuid の割り当てはやめる）
- アカウントは Debian 標準の `useradd` で作る（systemd の userdb は使わない）
- 各マシンの管理用アカウントの名前は `gop`（一度 `admin` にしたが、ml-gates や CI マシンなど既存のマシンがすでに `gop` で動いているため戻した）。名前は `ml-infra` の設定 `admin_user` に1か所だけ書き、予約語にも加える。新しいマシンの受け入れは `10_machine_onboarding.md`
- アラートのしきい値は git で管理する（`/config` からは外す）
- 状態の収集とアラートは Prometheus と Alertmanager に任せる（`04_status_spec.md`）
- 承認済みの共有の取り消しは、管理者が管理コンソールで revoke する。Bot は `#ml-admin` に取り消す共有を投稿する
- 自分のデータを消すコマンドは `/wipe`。そのマシンのアカウント・ホーム・Tailscale の共有をまとめて消す。全員が使える。`/delete` は管理者だけ
- `/delete` したらプロセスはすぐに止める。データの削除は `delete_at`（約1か月後）まで待ち、それまでは `/restore` で戻せる。予定日時が来たら `deleted` フラグを立て、全データ（各マシンのホーム、NAS の個人フォルダ）を消す。削除後に同じ名前で再登録すると、新しい UID になる
- NAS は、個人フォルダ（本人だけ）とデータセット（全員が追加できる。消せるのは置いた本人だけ）に分ける
- ロールを外された人は Bot のコマンドを使えないが、`/delete` の対象にはできる
- ml-gates は冗長化できる設計にしておくが、今は実装しない
- SSH 公開鍵は利用者が直接貼り付ける（GitHub からは取得しない）。複数本をまとめて登録できる。追加と削除は `/key` で行う
- ml-gates のレジストリと設定は、restic で NAS と、別拠点のマシンの共有ディスクの2か所に、1時間ごとにバックアップする
- 占有のコマンド名は `/acquire` から `/request` に変える
- 期限などの設定値は、管理者が `/config` で変えられる。マシン単位の値は、タグかマシンごとに上書きできる
- マシンにはグループタグを付ける（`nvidia`・`amd`・`multigpu` などは自動で付き、それ以外は手で付ける）。コマンドの対象指定、`/package`、`/config`、構成管理で使う
- パッケージは `/package` で申請し、管理者が承認する。削除は管理者だけができ、全マシンから消す
- タグはマシン定義と同じく git で管理する
- 空きマシンに前の人のプロセスが残っていたら、次に占有した時点で止める（「次の利用者がいればプロセスを止めて明け渡す」の原則に合わせる）
- 「空いている1台だけを取る」指定（`any:`）は今は作らない
- リモートデスクトップは、`/request` で `desktop` を付けた占有にだけ用意する。RDP（GNOME Remote Desktop）と Sunshine を用意する。占有の途中でも `/desktop on|off` で切り替えられる（`11_remote_desktop.md`）
- 再起動したら、占有の状態（デスクトップを含む）を自動で戻す。戻せなければ占有者に `/desktop on` のやり直しを頼む（§8.5）
- OS のセキュリティ更新は自動で入れ、再起動は誰も使っていないときにだけ行う（§8.6）
- ml-gates は main ブランチを見て自動で更新する（`09_software_architecture.md` §6）
- 利用者向けの案内は1画面に収め、「いつもの PC と違うところ」だけを書く（`12_user_guide.md`）
- 利用者は Tailscale で SSH したら、普通の Linux マシンとして使える形にする。独自のコマンドは覚えさせない。sudo は `reboot`、`systemctl restart docker`、ホームの下の `chown -R` だけを許す（§8.4）
- NAS は NFSv3 で共有する（SMB と SFTP は使わない）。ML 用の領域は NFS 専用の共有フォルダに置き、接続元は `192.168.200.0/24` に限る。squash は接続元ごとに分け、ML マシンは root_squash、ml-gates だけ no_root_squash にする（§12）
- 遠隔の共有ディスクには SFTP でつなぐ。マウントはせず、restic の SFTP リポジトリとして直接書き込む（§14.2）

## 19. 未決事項

- 誤削除に備えて、NAS のスナップショットを使うか
- 承認済みの共有が、招待の削除だけで外れるか（M4 で確かめる。外れなければ、今の手順どおり管理者がコンソールで revoke する）
- `booked` と `expiring` の通知を入れるか（案: 入れる）
- ロールを外された人の、今の占有をどうするか（案: 期限まで残す）
