# リモートデスクトップ（叩き台 v0.1）

最終更新: 2026-12-12
関連: `02_user_management_spec.md`（`/request`、占有）／ `10_machine_onboarding.md`（構成管理）／ `06_investigations.md`（#11、#12）

---

## 1. 方針

- 普段の利用は SSH だけで済ませる。デスクトップは、VRChat や Resonite などの 3D 空間を使う開発のときだけ、**`/request` で頼んだ人にだけ**用意する
- 1台を1人で占有する方式なので、デスクトップもマシンに1つだけでよい。占有者のためのデスクトップを、GPU の上で1つ動かす
- 見る手段は2つ用意し、どちらも同じデスクトップを映す
  - **RDP**（GNOME Remote Desktop）: 普通の作業用。Windows や macOS に標準か公式のクライアントがあり、追加で覚えることが少ない
  - **Sunshine**（Moonlight で見る）: 3D の表示やゲームのように、遅延と画質が大事なとき用。NVENC で GPU が直接エンコードする
- デスクトップを頼まなかった占有では、画面のセッションを一切動かさない（GPU のメモリを使わない）

## 2. Debian で使える主なリモートデスクトップ

| ツール | 方式 | 特徴 | 採否 |
|---|---|---|---|
| GNOME Remote Desktop | RDP | GNOME 標準。今の GNOME の画面をそのまま共有する方式と、GDM から別のセッションにログインする方式がある。Wayland で動く | **採用**（共有する方式） |
| xrdp | RDP | 接続ごとに独立した X11 のセッションを作る。標準のままでは GPU を使わない | 不採用（GPU の 3D を映せない） |
| KRdp | RDP | KDE Plasma 6 の RDP サーバー | 不採用（デスクトップは GNOME に統一する） |
| TigerVNC / x11vnc | VNC | 古くからある。遅く、暗号化は別に考える必要がある | 不採用 |
| Sunshine | 独自（Moonlight） | ゲーム配信用。遅延が小さく、NVENC を使う | **採用**（3D 用） |

## 3. 使い方（利用者から見た流れ）

1. Discord で `/request gpu-a 2d desktop:True`
2. 占有が始まると、DM に接続情報が届く
   - RDP: `gpu-a:3389`、ユーザー名と、この占有のためだけのパスワード
   - Sunshine: Moonlight で `gpu-a` を追加する。初回はペアリングの PIN を `https://gpu-a:47990` に入れる（ログインは RDP と同じパスワード）
3. Tailscale につながっていれば、RDP クライアントか Moonlight でそのまま開ける
4. Steam（VRChat、Resonite など）は、デスクトップの中で普通に起動する。ゲーム本体は各自のホームに入る

- `desktop` を付けなかった占有では、これまでどおり SSH だけになる
- 占有の途中でも `/desktop gpu-a on` で付けられ、`/desktop gpu-a off` で外せる（§3.1）
- 予約のときに `desktop:True` を付けておけば、明け渡された時点でデスクトップも用意される

### 3.1 `/desktop <machine...> on|off`

- 使えるのは、そのマシンの占有者だけ（管理者は他人の占有にも使える）
- `on`: §4.2 の「始まる」と同じ準備をし、接続情報を DM で送る。すでに `on` なら、接続情報を送り直すだけ
- `off`: 確認ボタンのあと、デスクトップのセッションだけを止める（画面の中のアプリ、Steam などは終了する）。SSH のセッションやジョブ、Docker のコンテナは止めない。ポートを閉じ、パスワードを捨てる
- `on` と `off` は何度でも切り替えられる。`on` にするたびにパスワードは作り直す
- `remote-desktop` タグのないマシンではエラーにする
- 返信は本人だけ。`#ml-activity` には出さない

## 4. 仕組み

### 4.1 画面

- デスクトップ環境は GNOME（Wayland）に統一する
- 対象は `remote-desktop` タグの付いたマシン
- 画面をどの GPU で描くかは、マシン定義の `display` でマシンごとに決める

| `display` | 画面を描く GPU | NVIDIA ドライバ | 仮想モニター | Sunshine のエンコード |
|---|---|---|---|---|
| `nvidia`（既定） | NVIDIA の GPU | 画面用の部品も含む `nvidia-driver` | NVIDIA の映像出力に EDID を読み込ませる（ダミープラグは使わない） | NVENC |
| `igpu` | CPU 内蔵の GPU（Ryzen の内蔵グラフィックなど） | 計算用だけの `nvidia-driver-cuda`（画面用の部品を入れない） | マザーボードの HDMI にダミープラグ、または内蔵 GPU の出力に EDID | VAAPI（内蔵 GPU） |

- `igpu` は、NVIDIA の GPU を計算だけに使い、画面の描画に一切使わせたいマシン用。画面用の部品を含むドライバを入れると、内蔵 GPU の出力にダミープラグを挿していても、GNOME が NVIDIA の GPU で描画してしまうことがあった。計算用だけのドライバにすると、NVIDIA の GPU は画面に使われなくなる
- `display` を書かなければ `nvidia` として扱う
- マシンの普段の起動先は `multi-user.target`（画面なし）にしておく

### 4.2 占有の開始と終了

| 場面 | `mlgate` がすること |
|---|---|
| `desktop:True` の占有が始まる、または `/desktop on` | 占有者を GDM の自動ログインに設定し、`graphical.target` に切り替える。この占有だけのパスワードを作り、GNOME Remote Desktop（RDP）と Sunshine の Web 画面に設定する。占有者のユーザーサービスとして Sunshine を起動する。RDP と Sunshine のポートを開ける |
| `/desktop off` | ポートを閉じ、デスクトップのセッションだけを `loginctl terminate-session` で止める。自動ログインを外して `multi-user.target` に戻す。パスワードを捨てる |
| 占有が終わる（期限切れ、`/release`、明け渡し） | ポートを閉じ、自動ログインを外して `multi-user.target` に戻す。パスワードを捨てる |

- 予約者がいない期限切れでは、これまでどおりプロセスを止めない。ただし、デスクトップのポートは閉じ、パスワードも捨てる（期限が切れた人は入れない）。セッションは、次の占有のときにほかのプロセスと一緒に止まる
- 明け渡しでは、`user-<uid>.slice` を止めるときにデスクトップのセッションも一緒に止まる
- マシンが再起動したときは、`mlgate-boot.service` がデスクトップを自動で立ち上げ直す。だめなら占有者に `/desktop on` のやり直しを DM で頼む（`02` §8.5）
- Sunshine のペアリング情報は、利用者のホームの `~/.config/sunshine/` に残る。次に同じマシンを使うときは、ペアリングし直さなくてよい

### 4.3 ポート

| 用途 | ポート |
|---|---|
| RDP | 3389/tcp |
| Sunshine | 47984、47989、47990、48010/tcp、47998〜48000/udp |

- 普段は nftables で閉じておき、デスクトップ付きの占有の間だけ開ける
- 共有を受けている人は、占有していなくてもポートに届く。そのため、接続にはこの占有だけのパスワードを必須にする

### 4.4 入れるもの（`remote-desktop` タグ）

- `gdm3`、GNOME の最小構成（`gnome-session`、`gnome-shell`、`nautilus`、`gnome-terminal`）、`gnome-remote-desktop`
- Sunshine（公式の .deb）。KMS で画面を取り込むため、`cap_sys_admin` を付ける
- Steam（`steam-installer`。32bit のライブラリが要る）
- 仮想モニターの EDID と、カーネルの起動オプション

## 5. 決めたこと

- デスクトップは、`/request` の `desktop` オプションか `/desktop on` で頼んだ占有にだけ用意する。占有の途中で `/desktop on|off` で切り替えられる
- RDP（GNOME Remote Desktop）と Sunshine の両方を用意し、同じデスクトップを映す
- 接続のパスワードは占有ごとに作り直し、DM で渡す
- デスクトップ環境は GNOME に統一する
- 画面を描く GPU はマシンごとに `display: nvidia | igpu` で決める。`igpu` のマシンでは NVIDIA のドライバを計算用だけにする
- KVM over IP（と、サーバー向けマザーボードの BMC）は管理者だけが使う。利用者のデスクトップには使わない。BIOS、電源、OS の入れ直しまで触れるため、利用者に渡すと「普通の PC として使える」範囲を超える（`01_resources.md` の「管理者の遠隔操作」）

## 6. 未決事項

- 計算用に AMD の GPU を積んだマシンにも対応するか（`display: igpu` と同じく VAAPI で動く見込み）
- 調査事項 #11、#12（`06_investigations.md`）
