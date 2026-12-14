# パッケージ管理 仕様書（叩き台 v0.3）

最終更新: 2026-12-14
関連: `01_resources.md`（マシン定義・タグ）／ `02_user_management_spec.md`（Bot、`mlgate` CLI、レジストリ）／ `11_remote_desktop.md`（`remote-desktop` タグ）

---

## 1. 範囲

- ML マシンに入れる **OS パッケージ（apt など）** を、Discord から申請・追加・削除できるようにする
- 対象外
  - Python などの言語パッケージ。これは各自がホームかコンテナで管理する（利用者は sudo なしで uv や conda を使う）
  - 外部リポジトリ（PPA など）の追加、URL を指定した `.deb` の導入。これらは管理者が構成管理で行う
  - OS のアップグレード方針（unattended-upgrades など）

## 2. 2種類のパッケージ

| 種類 | 入れ方 | 正本 | `/package` で消せるか |
|---|---|---|---|
| **基本パッケージ** | git の `packages/base.yaml` に書く。ml-gates が変更を見つけて、全マシンに同期する | git | 消せない（git から消す） |
| **追加パッケージ** | `/package` で入れる | レジストリの `packages` テーブル | 管理者が消せる |

- **承認なしで入れてよいものは、すべて基本パッケージにする**。追加パッケージは、承認を必要とするものだけになる
- ドライバ（NVIDIA、ROCm）、外部リポジトリの追加、設定ファイルのように、パッケージ名だけでは済まないものは構成管理（`provision/`）で入れる。`base.yaml` には、設定済みのリポジトリから入れられるパッケージ名だけを書く
- マシンごとに、`mlgate` が入れたもの（基本と追加の両方）の一覧を `/etc/mlgate/packages.json` に記録する。どちら由来かも残す。削除の対象になるのは、この一覧にあるパッケージだけ

### `packages/base.yaml`（案）

```yaml
all:
  # 基本ツール
  - ca-certificates
  - curl
  - wget
  - gnupg
  - git
  - git-lfs
  - gh            # GitHub CLI（Debian の main にある版）
  - vim
  - tmux
  - htop
  - btop
  - nvtop
  - tree
  - jq
  - rsync
  - zip
  - unzip
  - build-essential
  # メディア（動画・音声・画像・カメラ）
  - ffmpeg
  - sox
  - imagemagick
  - mediainfo
  - v4l-utils
tags:
  nvidia: []
  remote-desktop:
    - obs-studio
    - firefox-esr
    - mpv
    - pavucontrol
    - v4l2loopback-dkms   # OBS の仮想カメラ
```

- マシンに入るべき基本パッケージは「`all` ＋ そのマシンに付いたタグの分」
- git から行を消すと、そのパッケージは同期のときにマシンから消える（§5 と同じく模擬実行で確認する）
- `gh` は Debian の main の版を使う（GitHub 公式の apt リポジトリより古い）。新しい版が要るようになったら、構成管理で公式リポジトリを足し、パッケージ名はそのまま `base.yaml` に残す
- `build-essential` は、pip や uv がソースからビルドする拡張（C/C++）のために入れる
- メディア系は `all` に入れる。前処理やデータセット作り（動画の切り出し、音声の変換、カメラの確認）はデスクトップなしの SSH でも使うため
- **Steam は `base.yaml` に書かず、構成管理の `remote_desktop` デプロイで入れる**。パッケージ名だけでは済まないため
  - `contrib` リポジトリと i386 の multiarch（`dpkg --add-architecture i386`）を有効にする
  - 利用許諾の debconf の質問（`steam/question`、`steam/license`）を事前に答えておく。答えていないと、noninteractive の apt で入れられない
  - `steam-installer` と、32bit の GL ライブラリを入れる。`display: nvidia` のマシンは NVIDIA の 32bit ライブラリ（`nvidia-driver-libs:i386`）、`display: igpu` のマシンは Mesa の 32bit ライブラリ（`libgl1-mesa-dri:i386`）
- `v4l2loopback-dkms` のモジュールの読み込みは、構成管理の `remote_desktop` デプロイで設定する
  - `/etc/modules-load.d/v4l2loopback.conf` で起動時に読み込む。`/etc/modprobe.d/v4l2loopback.conf` に `options v4l2loopback exclusive_caps=1 card_label="OBS Virtual Camera"` を書く
  - 前もって読み込んでおくのは、OBS が仮想カメラを始めるときに `pkexec modprobe` を呼び、利用者に root の認証を求めてしまうため（利用者は root のパスワードを持たない）
  - DKMS のビルドに要るカーネルヘッダーは、NVIDIA ドライバの DKMS のために入っている（`remote-desktop` のマシンは `display: igpu` でも `nvidia-kernel-open-dkms` を使う）
- GNOME 一式、`gdm3`、`gnome-remote-desktop`、Sunshine も、設定と組で入れるので構成管理側に置く（`11_remote_desktop.md` §4.4）

## 3. データモデル（レジストリに追加するテーブル）

```sql
CREATE TABLE packages (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,              -- apt のパッケージ名
  target        TEXT NOT NULL,              -- 対象の指定（例: all, tag:nvidia, gpu-4090-a）
  state         TEXT NOT NULL,              -- pending | approved | rejected | removed
  reason        TEXT,                       -- 申請理由
  requested_by  INTEGER REFERENCES users(id),
  requested_at  TEXT NOT NULL,
  decided_by    INTEGER REFERENCES users(id),
  decided_at    TEXT,
  reject_reason TEXT
);
CREATE UNIQUE INDEX packages_live ON packages(name) WHERE state IN ('pending', 'approved');

CREATE TABLE package_requesters (           -- 同じパッケージを複数人が申請したときにまとめる
  package_id  INTEGER NOT NULL REFERENCES packages(id),
  user_id     INTEGER NOT NULL REFERENCES users(id),
  PRIMARY KEY (package_id, user_id)
);

CREATE TABLE package_status (               -- マシンごとの反映状況
  package_id  INTEGER NOT NULL REFERENCES packages(id),
  machine     TEXT NOT NULL,
  state       TEXT NOT NULL,                -- installed | failed | removed
  version     TEXT,
  message     TEXT,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (package_id, machine)
);
```

- `machines` テーブルに `packages_synced INTEGER NOT NULL DEFAULT 1` を追加する。0 なら、そのマシンへの再適用が必要
- 「あるマシンに入るべきパッケージ」は、基本パッケージ（`base.yaml`）と、`state = 'approved'` の追加パッケージのうち `target` がそのマシンに当てはまるもの、の和集合とする

## 4. コマンド

対象 `[target]` の書き方は `01_resources.md` の「対象の指定方法」と同じ（マシン名、`tag:...`、`all`）。省略したら `all` になる。

### `/package request <name> [target] [reason]`（全員）

1. 名前を検証する（`^[a-z0-9][a-z0-9+.-]+$`）
2. 対象の中で動いているマシンを1台選び、`mlgate pkg-check <name>` でリポジトリにあるかを確かめる。候補のバージョンと説明文（`apt-cache show` の Description）を取る
   - 見つからなければエラーを返す
   - 基本パッケージに入っている場合や、承認済みで対象も含まれている場合は、「入っています」と返す
   - 同じ名前の申請が審査待ちになっていれば、申請者として追加するだけにする
3. 管理者チャンネルに投稿する。載せる内容は、申請者、パッケージ名、バージョン、説明文、展開後の対象マシン、理由。**［承認］［却下］ボタン**を付け、却下のときは理由を入力する
4. 結果は申請者全員に DM で知らせる。承認されたときは、マシンごとの反映結果も送る

### `/package add <name> [target]`（管理者のみ）

- `request` と同じ検証をして、承認を待たずに `approved` として登録し、すぐに反映する
- すでに承認済みのパッケージに使うと、対象を書き換える（対象から外れたマシンでは削除される）

### `/package remove <name> [target]`（管理者のみ）

- 確認ボタンのあとに削除する。`target` を省略したら **全マシンから**削除する（パッケージを `state = 'removed'` にする）
- `target` を指定したときは、そのマシン群だけを対象から外す（`target` を書き換える）
- 基本パッケージや、`/package` で入れたものでないパッケージは消せない（エラーを返す）
- 削除の前に `apt-get -s remove` で模擬実行し、**基本パッケージまで一緒に消えてしまう場合は中止する**（どのパッケージが消えるかを返す）

### `/package list [target]`（全員）

- 追加パッケージの一覧: 名前、対象、申請者、承認者、マシンごとの状態（入っている／失敗／反映待ち）
- 審査待ちの申請も表示する

## 5. マシンへの反映（`mlgate` に追加するサブコマンド）

| サブコマンド | 処理 |
|---|---|
| `pkg-check <name>` | `apt-cache policy` と `apt-cache show` で、候補のバージョンと説明文を返す。基本パッケージかどうかも返す |
| `pkg-apply`（stdin で、そのマシンに入るべきパッケージの一覧を、基本・追加の区別付きで渡す） | 今の `packages.json` との差分を計算して、入れる・消すを行う。結果を `packages.json` に書き、パッケージごとの結果を JSON で返す |

`pkg-apply` の中身:

```
apt-get update                                   # 一覧が1時間より古いときだけ
DEBIAN_FRONTEND=noninteractive apt-get install -y -o DPkg::Lock::Timeout=600 <追加分>
DEBIAN_FRONTEND=noninteractive apt-get remove  -y -o DPkg::Lock::Timeout=600 <削除分>
```

- パッケージ名は配列のまま渡し、シェルを経由させない
- `autoremove` は行わない（依存関係で入ったパッケージは残す）
- ほかの処理と同時に動かさないよう、flock で排他する

**反映のタイミング**

- 承認したとき、`add` したとき、`remove` したとき: 対象のマシンにすぐ反映する
- git の `base.yaml` が変わったとき（ml-gates が5分ごとに確認する）: 全マシンに反映し、結果を管理者チャンネルに投稿する
- 1時間ごとの定期処理: `packages_synced = 0` のマシン（停止していたマシンなど）に再適用する
- マシン定義やタグが変わったとき: 全マシンの「入るべき一覧」を計算し直して再適用する。タグが付いたマシンには入り、外れたマシンからは消える
- 新しいマシンを追加したとき: 初めて構成管理を流したあとに適用する
- 失敗したら `package_status` を `failed` にし、管理者チャンネルに通知する

## 6. OS の違いへの対応

- v0.1 は Debian（apt）だけを対象にする
- 他の OS を足すときは、`packages` に OS ごとのパッケージ名の対応（例: `{"debian": "build-essential", "fedora": "@development-tools"}`）を持たせる。`mlgate pkg-apply` は OS ごとのパッケージマネージャーを使い分ける

## 7. セキュリティ

- 入れられるのは、構成管理で設定済みのリポジトリにあるパッケージだけ
- 承認するのは管理者だけ。`/package add` と `/package remove` も管理者だけが使える
- 名前を検証し、引数は配列で渡すので、コマンドの注入はできない
- 操作はすべて `events` に記録し、管理者チャンネルに投稿する

## 8. 決定ログ

- 承認なしで入れてよいものは、すべて基本パッケージにする（自動承認の許可リストは作らない）
- 基本パッケージは git で管理し、ml-gates が変更を監視して全マシンに同期する
- `/package remove` は管理者だけ。対象を省略すると全マシンから消す
- 2026-12-14: `all` に基本ツール（`ca-certificates`、`gh`、`wget`、`gnupg`、`jq`、`rsync`、`zip`/`unzip`、`tree`、`btop`、`build-essential` など）とメディア系（`ffmpeg`、`sox`、`imagemagick`、`mediainfo`、`v4l-utils`）を入れる。`remote-desktop` タグに `obs-studio`、`firefox-esr`、`mpv`、`pavucontrol`、`v4l2loopback-dkms`（OBS の仮想カメラ。モジュールの設定は構成管理）を入れる。Steam は事前設定（contrib、i386、debconf）が要るので構成管理で入れる

## 9. 未決事項

- サービスとして常駐するパッケージ（デーモンが起動するもの）を、追加パッケージで許すか
- 削除したときに設定ファイルまで消すか（今の案では `remove` なので残す。`purge` にはしない）
