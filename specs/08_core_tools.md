# 既存ソフトと基本ツールの使い分け

最終更新: 2026-12-12
関連: `02_user_management_spec.md`、`04_status_spec.md`

---

## 1. 結論

- 方針（占有・予約・期限の扱い、Discord の画面、Tailscale の共有）は自前の小さなコードで持つ
- その下の仕組みは、OS や定番の基本ツールに任せる
- Slurm のような「方針ごと持ち込む」ソフトは使わない

## 2. Slurm を使わない理由

| 合わない点 | 内容 |
|---|---|
| 期限後のプロセス | `pam_slurm_adopt` は SSH で起動したプロセスもジョブとして追跡し、ジョブが終わると片付ける。「期限後も、予約者がいなければ止めない」という決定と合わない |
| 使い方の前提 | Slurm はジョブを投入する仕組みで、「マシンを期限付きで借りて SSH で直接使う」場合はダミーのジョブが必要になる |
| 運用の重さ | slurmctld、munge、アカウント管理などを、数台の規模で抱えることになる |

- 「占有していない人は SSH で入れない」という考え方は `pam_slurm_adopt` と同じ。実装は自前の `AuthorizedKeysCommand` で行う

## 3. 使う基本ツール

| 必要な機能 | 基本ツール | 状態 |
|---|---|---|
| ログインの可否 | sshd の `AuthorizedKeysCommand` | 採用 |
| アカウント | Debian 標準の `useradd` | 採用（userdb は使わない。§4） |
| プロセスの停止 | systemd のユーザーごとの cgroup（`systemctl stop user-<uid>.slice`）と `docker stop` | 採用 |
| GPU を使っている人の判定 | `/proc/<pid>/cgroup`（`user-<uid>.slice` / `docker-<id>.scope`） | 採用 |
| コンテナ | Docker（rootful）、nvidia-container-toolkit | 採用 |
| パッケージ | pyinfra（または Ansible）、git | 採用 |
| バックアップ | restic | 採用 |
| アラートのしきい値 | git のアラートルール | 採用 |
| 状態の収集とアラートの判定・通知 | node_exporter（textfile collector）、Prometheus、Alertmanager（Discord に直接通知できる） | 採用（§5） |

## 4. systemd userdb を使わない理由

- userdb は、`/etc/userdb/` に JSON のユーザー定義ファイルを置くだけでアカウントを作れる。SSH 鍵も同じファイルに書け、`userdbctl ssh-authorized-keys` で sshd に渡せる
- ただし Debian では標準の使い方ではない。`systemd-userdbd` などのパッケージの追加と、nsswitch の設定変更が必要になる。`adduser` などの Debian の道具や、多くの手順書は `/etc/passwd` を前提にしている
- Docker を主にしたので、rootless podman 用の subuid も不要になった。`useradd` の手順は3行で済み、userdb を使う利点は小さい
- そのため v1 は `useradd` にする。アカウントの作成と削除は `mlgate` の中に閉じているので、あとで userdb に替えても他の部分には影響しない

## 5. Prometheus と Alertmanager（採用）

詳細は `04_status_spec.md`。

- `mlgate` は占有状態と GPU の情報を `mlgate.prom` に書き出すだけにする。node_exporter がそれを読んで公開する。GPU 専用の exporter は入れない
- `/status` と `#ml-status` の常設メッセージは、Prometheus への問い合わせで作る。自前の状態収集は作らない
- アラートは Alertmanager に任せる。同じアラートをまとめる、繰り返し送らない、回復したら知らせる、という今の仕様どおりの動きが標準機能で賄える。しきい値は Prometheus のアラートルールとして git で管理する
- グラフは要らないので Grafana は入れない。データの保持期間も短くする（例: 2日）

**気になる点**

- ml-gates（Raspberry Pi）で Prometheus を動かしたときの負荷（台数が少ないので問題ないと見込む。試験環境で確かめる）
- イベント（明け渡し、期限切れなど）は、確実に届けたいので今まで通り Bot が `mlgate events` で受け取る。状態とイベントの経路は2つになる
- Alertmanager の Webhook は元の投稿を書き換えられないので、解消は新しい投稿として届く

## 6. Docker を主にすることの影響

- 利用者は docker グループに入り、実質 root を持つ。利用者を身元のわかる研究チームに限り、善意を前提にする（`02` §16）
- Docker はコンテナを誰が起動したかを記録しない。マシンを1人で占有する方式なので、コンテナは「占有者（いなければ最後の占有者）」のものとみなす（`02` §7.3、`04` §3）
- 明け渡しのときは、`mlgate.keep=true` ラベルのないコンテナをすべて止める。管理者・システムのコンテナにはこのラベルを付ける
- NAS は root_squash なので、root のコンテナは個人フォルダに書けない。NAS に書くときは `docker run --user "$(id -u):$(id -g)"` を使ってもらう
- 誰が docker を使ったかを後から追えるよう、auditd で `/var/run/docker.sock` への接続を記録する（提案）
