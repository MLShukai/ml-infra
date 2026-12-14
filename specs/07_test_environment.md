# 試験環境 計画（叩き台 v0.3）

最終更新: 2026-12-12
目的: 本番のマシンや利用者に触れずに、管理システム全体（Bot、`mlgate`、sshd の制御、NAS、Tailscale、バックアップ）を試す

---

## 1. 方針

- **3段階で試す**
  1. 単体テスト: ロジックだけを、外部のものを偽物に置き換えて試す（手元や CI で数秒で終わる）
  2. 結合試験: Proxmox 上の VM で、本番と同じ構成を小さく作って試す
  3. 実機での確認: 本物の GPU マシン1台だけで、GPU まわりを確かめる
- **本番と完全に分ける**: 別のネットワーク、別の Discord サーバー、別の tailnet、別の NAS を使う
- **作り直せるようにする**: VM はテンプレートから作り、スクリプトで丸ごと作り直せるようにする

## 2. 作りの前提

- コアと Discord を切り離し、外部とつながる部分はすべて差し替えられるようにする（`09_software_architecture.md`）
- 結合試験は Discord を使わず、CLI アダプタ（`mlgatectl`）から操作する。通知は画面に出す（`notifier = "console"`）
- Discord の動作確認は、試験用の Discord サーバーで最小限だけ行う
- `mlgate` も同様に、時計と GPU 情報の取得を差し替えられるようにする
- GPU がない VM では、`nvidia-smi` と `rocm-smi` の**偽物スクリプト**を PATH の先頭に置く。返す値（使用率、VRAM、温度、プロセス）はファイルで指定できるようにし、アラートや「GPU を使っている人」の表示を試せるようにする

## 3. 単体テストで試すこと

- 占有・予約・明け渡し・期限切れ・残りプロセスの停止の状態遷移（時計を進めて試す）
- 期間の解析と範囲の検証、設定値のスコープの解決（マシン → タグ → 全体）
- 対象の指定方法の展開（`tag:a+b`、カンマ区切りなど）
- UID の採番、ユーザー名と SSH 鍵の検証
- プロセスとコンテナの持ち主の判定（cgroup の文字列から利用者を決める処理）
- 削除予定 → 復元 → 実行の流れ
- パッケージの「入るべき一覧」の計算（基本 ＋ 追加、タグの増減）
- 通知の振り分け（どの出来事を、どのチャンネルや DM に送るか）

## 4. 結合試験の環境（Proxmox 上）

### 4.0 どこで動かすか

**KVM が使える Linux マシンなら、どこでも同じ手順で、使い捨ての Proxmox を立てて試験できる**ようにする。手元のマシンでも、CI のランナーでも同じ。

```
Linux ホスト（x86-64、KVM と入れ子の仮想化が有効）
└─ VM: Proxmox VE（使い捨て。ベースイメージの上に差分ディスクを重ねて起動する）
   ├─ t-gates  ├─ t-ml-1  ├─ t-ml-2  ├─ t-ml-3  └─ t-nas      ← 試験用の VM（入れ子）
```

- ホストに触れるのは、外側の Proxmox の VM 1台と、そのディスクイメージだけ。ホストのネットワークや設定は変えない（VM は libvirt の隔離された NAT ネットワークにつなぐ）
- 試験が終わったら差分ディスクを捨てる。毎回、まっさらな Proxmox から始まる
- 前提: x86-64、`/dev/kvm` が使えること、入れ子の仮想化が有効なこと（`kvm_intel nested=1` / `kvm_amd nested=1`）、メモリ 32 GB 以上（64 GB あると余裕がある）、8 コア以上、NVMe のディスク 500 GB 以上が目安。試験を小さく削って開発しにくくなるのを避けるため、この条件を満たす開発機を用意する（Linux を直接入れる）
- Mac や Windows での開発は対象にしない
- 研究室の Proxmox（本番に近い環境）に対しても、§4.0.1 の手順 3 以降をそのまま使える（接続先を変えるだけ）

#### 4.0.1 自動化の流れ

`justfile` の各レシピを順に実行する。ホストに `just` がある場合は `compose.e2e.yaml` の `e2e` コンテナへ自動的に委譲され、ホストに `just` がない場合も `docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base` のようにコンテナ内の `just` から同じ手順を実行できる（`e2e-up`〜`e2e-down` は `up -d --build e2e` と `exec -T e2e just ...` で実行する）。CI でも同じコマンドを使う。

| 手順 | レシピ | 内容 |
|---|---|---|
| 1 | `just pve-base`（初回だけ） | Proxmox VE の ISO を取ってきて、自動インストール用に作り直す（`proxmox-auto-install-assistant prepare-iso --fetch-from iso --answer-file answer.toml --on-first-boot first-boot.sh`）。それを QEMU で起動して無人でインストールし、ベースイメージ（qcow2）として保存する。初回起動のスクリプトで、試験用のブリッジ（192.168.250.0/24、NAT）、API トークン、Debian の cloud-init テンプレートを用意しておく |
| 2 | `just e2e-up` | ベースイメージの上に差分ディスクを重ねて Proxmox を起動する。API が応答するまで待ち、OpenTofu（bpg/proxmox プロバイダ）で試験用の VM を5台作る。`t-gates` に ml-gates のコードを配り、試験用の `machines.yaml` を読ませて、ML マシン役の VM を本番と同じ受け入れの流れ（`10_machine_onboarding.md`）で受け入れる。Tailscale の手順は、試験用 tailnet の認証情報があるときだけ行い、なければ飛ばす |
| 3 | `just e2e-test` | pytest で結合試験（§5 のシナリオ）を流す。操作は `t-gates` 上の `mlgatectl`（CLI アダプタ）を SSH で呼んで行い、結果は各 VM に SSH して確かめる（ログインできるか、プロセスやコンテナが止まったか、など） |
| 4 | `just e2e-down` | ログや結果を `artifacts/` に集めてから、差分ディスクを捨てる |

- `proxmox-auto-install-assistant`・QEMU・OpenTofu・`apt-cacher-ng` はホストに直接入れず、`compose.e2e.yaml`（`e2e/Dockerfile`）の Debian コンテナの中で動かす（ホストの環境を汚さないため）
- 試験用の VM へは、外側の Proxmox を踏み台にして SSH でつなぐ（`ProxyJump`）
- Tailscale と Discord を使う試験は、必要な認証情報が環境変数で渡されたときだけ動かす。渡されなければ飛ばす

#### 4.0.2 CI

- GitHub Actions の self-hosted ランナーを、KVM と入れ子の仮想化が使える Linux マシンに置く（研究室の Proxmox 上の VM でもよい。その場合は入れ子がもう一段深くなる）
- プルリクエストでは単体テストと表示のテストだけを流す。結合試験（`just e2e-up e2e-test e2e-down`）は、main への取り込み時と、毎晩1回流す
- 単体テスト、表示のテスト、CLI アダプタでコアを動かす試験は、Proxmox がなくてもどの Linux 上でも動く

### 4.1 構成

| VM | 役割 | 大きさの目安 |
|---|---|---|
| `t-gates` | ml-gates の代わり（Bot、レジストリ、定期処理、Prometheus、Alertmanager） | 2 vCPU / 2 GB |
| `t-ml-1` | ML マシン（タグ: `nvidia`、偽の GPU 2枚 → `multigpu`） | 2 vCPU / 2 GB |
| `t-ml-2` | ML マシン（タグ: `nvidia`、偽の GPU 1枚） | 2 vCPU / 2 GB |
| `t-ml-3` | ML マシン（タグ: `amd`） | 2 vCPU / 2 GB |
| `t-nas` | NFS サーバー（Debian の nfs-kernel-server）。バックアップの遠隔保存先も兼ねる | 1 vCPU / 1 GB |
| 外側の Proxmox の VM | 上の VM をすべて載せる | 8 vCPU / 12 GB |

- 開発機でも CI でも、同じ大きさで動かす（手元だけ小さくすることはしない）
- 受け入れの手順（`10_machine_onboarding.md`）は毎回 apt でパッケージを入れるので、ホストに apt-cacher-ng を置いて、2回目以降のダウンロードを省く。`e2e-up` の時間の大半はここなので、これで大きく縮む

- **LXC ではなく VM を使う**。podman をやめたので subuid の問題はなくなったが、ML マシン役では Docker を動かす必要がある。Proxmox は LXC の中で Docker を動かす構成を推奨していない。また、systemd の cgroup（`user-<uid>.slice`、`docker-<id>.scope`）の見え方も本番と変わってしまう
- ネットワークは、本番の 192.168.200.0/24 とは別のブリッジ（例: 192.168.250.0/24）にする。外へ出る通信だけを許す
- VM は、Debian の cloud-init テンプレートから作る。作成には OpenTofu の Proxmox プロバイダ（bpg/proxmox）を使い、接続先を切り替えるだけで、使い捨ての Proxmox でも研究室の Proxmox でも同じ構成を作れるようにする
- 構成管理（`ml-infra/provision/`）は本番と同じものを流す。違うのは試験用の `machines.yaml` だけにする

### 4.2 外部サービス

| 対象 | 試験での用意 |
|---|---|
| Discord | 結合試験では使わない（`notifier = "console"`）。Discord 固有の確認だけ、試験用のサーバーと試験用の Bot（トークンは本番と別）で行う。チャンネルとトークンは `config/test.toml` と環境変数で切り替える |
| Tailscale | 試験用の tailnet（管理者アカウントを別に用意）。共有を受ける側として、個人アカウントを2つほど用意する |
| git リポジトリ | `ml-infra` の試験用ブランチ、または試験用のリポジトリ |
| NAS | `t-nas` の NFS。root_squash の振る舞いはここで試す。UGREEN 固有の設定は調査事項 #3 で別に確かめる |

### 4.3 時間のかかる試験

- 期限切れや明け渡しを数分で試せるように、試験環境では `/config` で期間の下限を分単位まで下げられるようにする（本番では下限 `1h` のまま）

## 5. 結合試験のシナリオ

| # | シナリオ | 確かめること |
|---|---|---|
| 1 | `/register` → `/request` → SSH | アカウントと共有の作成、招待の DM、占有者だけがログインできる |
| 2 | 他人が SSH する | 鍵認証で拒否され、Banner に占有者が出る |
| 3 | 占有中に別の人が `/request` | 予約になり、期限で明け渡され、前の人のプロセスが止まり、両者に DM が届く |
| 4 | 予約なしで期限切れ | プロセスが動き続け、`/status` が「空き（残りあり）」になる。次の `/request` で止まる |
| 5 | `docker run --gpus all` で GPU コンテナを起動する（実機） | GPU が見え、`/status` で占有者の GPU 利用として数えられる |
| 5b | 占有中に Docker コンテナを動かしたまま、予約者に明け渡す | `mlgate.keep` のないコンテナが止まり、keep 付きのコンテナは残る |
| 5c | root のコンテナと `--user` 付きのコンテナから NAS に書く | root では個人フォルダに書けず、`--user` なら書ける |
| 6 | `/wipe` | アカウントとホームが消え、共有の取り消し依頼が `#ml-admin` に出る |
| 7 | `/delete` → `/restore` → `/delete` → 実行 | すぐログイン不可になる、元に戻る、期限で全データが消える、同じ名前の再登録で新しい UID になる |
| 8 | `/package request` → 承認 | 対象タグのマシンにだけ入る。止まっていたマシンには、復帰したあと入る |
| 9 | `base.yaml` を git で変更 | 5分以内に全マシンへ同期され、`#ml-admin` に結果が出る |
| 10 | `t-ml-2` を止める | `/status` が「応答なし」になり、5分で Alertmanager から `#ml-alerts` に出る。起動したら「解消」が出る |
| 10b | `alerts/` のしきい値を git で変える | ml-gates が取り込み、Prometheus が新しいルールで判定する |
| 11 | `t-gates` を壊して復旧する | バックアップから戻し、マシン側との突き合わせ（`mlgate accounts`）で抜けを見つけられる |
| 12 | ml-gates が止まっている間に期限が来る | マシン単独で明け渡しが起き、ml-gates の復帰後に通知がまとめて届く |
| 13 | `/config` のタグ上書き | `tag:multigpu` の上書きが `t-ml-1` にだけ効く |
| 14 | 受け入れ（`e2e-up` の中で毎回行われる） | 全手順が通り、`state = active` になる。途中で止めてから再実行しても、最後まで終わる |
| 15 | 取り外し | `machines.yaml` から消すと、新しい `/request` を受け付けなくなり、後片付けのあと `retired` になる |

## 6. 本番への出し方

1. 結合試験のシナリオを全部通す
2. 本番の ML マシンのうち1台だけに `mlgate` を入れ、管理者だけで数日使う（実機の GPU、NAS、Tailscale の確認）
3. 利用者を少しずつ増やし、残りのマシンも順に入れる
- 試験環境は本番に出したあとも残し、仕様を変えたときの確認に使う
