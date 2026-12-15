# OS 初期インストールガイド（Ventoy + Debian preseed）

このガイドは、新規 ML マシンに Debian を初期インストールし、[`specs/10_machine_onboarding.md`](../specs/10_machine_onboarding.md) §2 の受け入れ前提（SSH 接続・管理ユーザー `gop`・`NOPASSWD` sudo・固定 IP）までを再現性高く構築する手順をまとめたものです。

## 目的と自動化の範囲

Ventoy の Auto Installation Plugin と Debian preseed を使い、実機ごとの差異がない初期設定を自動化します。

- **自動化される項目**:
  - 管理ユーザー（既定 `gop`、root ログイン無効）とパスワード設定
  - 管理用 SSH 公開鍵（`~gop/.ssh/authorized_keys`）と `NOPASSWD:ALL` sudoers（`/etc/sudoers.d/90-gop`）
  - 基本パッケージ（`standard`・`ssh-server`・`sudo`・`curl`）および `non-free-firmware` リポジトリの有効化
  - ロケール（`en_US.UTF-8`）・キーボード（`jp`）・タイムゾーン（`Asia/Tokyo`）・NTP
  - `ath12k`（Qualcomm Wi-Fi 7）の事前・永続ブラックリスト化と `initramfs` 再生成
  - `/etc/dhcpcd.conf` の `duid` → `clientid` 切替（MAC ベースの固定 DHCP リース向け）
- **毎回手動で入力・確認する項目**:
  - **ホスト名**: Ventoy 起動時のプロンプト（`$$HOSTNAME$$`）で入力します。
  - **ディスク分割**: 機種ごとに NVMe/SATA の構成が異なるため、誤消去を防ぐ目的でインストーラーの対話画面を残しています。

## git 管理の方針（秘密情報の分離）

このリポジトリは公開されているため、**パスワードハッシュや運用者個人の SSH 公開鍵ファイルは git にコミットしません**。

| ファイル                                                                                          | git 管理   | 役割                                                                      |
| ------------------------------------------------------------------------------------------------- | ---------- | ------------------------------------------------------------------------- |
| [`provision/ventoy/ventoy.json`](../provision/ventoy/ventoy.json)                                 | 管理対象   | Ventoy の ISO と preseed テンプレートの対応定義                           |
| [`provision/ventoy/debian-preseed.cfg.template`](../provision/ventoy/debian-preseed.cfg.template) | 管理対象   | 秘密情報をプレースホルダ化した Debian preseed テンプレート                |
| [`provision/ventoy/render_preseed.py`](../provision/ventoy/render_preseed.py)                     | 管理対象   | ローカルのパスワードハッシュと公開鍵一覧を差し込んで USB へ書き出す CLI   |
| 運用者の `authorized_keys` ファイル / 生成した `debian-preseed.cfg`                               | 管理対象外 | 各運用者のローカル端末または Ventoy USB 内のみに保持（`.gitignore` 対象） |

______________________________________________________________________

## 準備物

1. **Ventoy を導入済みの USB メモリ**
2. **Debian 13 netinst ISO**
   - 既定の [`provision/ventoy/ventoy.json`](../provision/ventoy/ventoy.json) は `/debian-13.8.0-amd64-netinst.iso` を参照しています。
   - ポイントリリースの更新で ISO ファイル名が変わる場合は、`provision/ventoy/ventoy.json` の `image` を合わせて更新します。
3. **管理用 SSH 公開鍵一覧ファイル（ローカル保管）**
   - `ml-gates` の管理用公開鍵（`/etc/ml-gates/ssh/id_ed25519.pub`）と、緊急保守を行う管理者の公開鍵を 1 行 1 鍵で記載したファイルを用意します（例: `~/.config/ml-infra/ventoy-authorized_keys`）。`#` 始まりのコメント行と空行は無視されます。
4. **管理ユーザー `gop` のパスワードハッシュ**
   - `openssl passwd -6` で SHA-512 ハッシュを生成します（コマンド履歴や git に平文パスワード・ハッシュを残さないよう環境変数または標準入力から渡します）。

______________________________________________________________________

## ステップ 1: Ventoy USB のセットアップ

1. **Debian ISO を USB ルートに配置する**

   Ventoy のデータパーティション（例: `/mnt/ventoy`）をマウントし、ISO をルート直下へコピーします。

   ```bash
   cp ~/Downloads/debian-13.8.0-amd64-netinst.iso /mnt/ventoy/
   ```

2. **preseed と `ventoy.json` を USB へ書き出す**

   `openssl passwd -6` で対話的にパスワードハッシュを生成し、`provision/ventoy/render_preseed.py` で USB へ直接書き出します。

   ```bash
   VENTOY_ADMIN_PASSWORD_HASH="$(openssl passwd -6)" \
     python3 provision/ventoy/render_preseed.py \
       --authorized-keys ~/.config/ml-infra/ventoy-authorized_keys \
       --ventoy-dir /mnt/ventoy
   ```

   - 出力内容だけを別ファイルへ書き出したい場合は、`--ventoy-dir` の代わりに `--output /path/to/debian-preseed.cfg`（または標準出力の `-`）を使います。
   - 管理ユーザー名を変更する場合は `--admin-user <name>` を指定します（既定: `gop`）。
   - ハッシュをファイルから読み込む場合は `--password-hash-file <path>`（または標準入力の `-`）を使えます。

3. **USB 内の配置を確認してアンマウントする**

   書き出し後の USB パーティションは次の構成になります。

   ```text
   /mnt/ventoy/
   ├── debian-13.8.0-amd64-netinst.iso
   └── ventoy/
       ├── ventoy.json
       └── script/
           └── debian-preseed.cfg
   ```

   書き込みをフラッシュしてから安全に取り外します。

   ```bash
   sync
   sudo umount /mnt/ventoy
   ```

______________________________________________________________________

## ステップ 2: 実機への OS インストール

1. 対象マシンの BIOS/UEFI ブートメニューから Ventoy USB を起動します。
2. Ventoy メニューで `debian-13.8.0-amd64-netinst.iso` を選択します。
3. Auto Installation 選択画面で **`Boot with auto install template`** を選び、`/ventoy/script/debian-preseed.cfg` を選択します。
4. Ventoy の変数入力プロンプトが表示されたら、**`HOSTNAME`** に `machines.yaml` へ登録する予定のマシン名（例: `gpu-4090-a`）を入力します。
5. インストーラーが自動で進み、**ディスク分割（Partition disks）** の画面で止まります。
   - **OS 用の SSD のみ** を選んでパーティション構成を行ってください。
   - `/home` 用のサブ SSD やデータ用の追加 HDD/SSD は、後の `machines.yaml`（`storage:` セクション）と `mlgatectl machine onboard` で安全ガード付きにフォーマット・UUID マウントするため、OS インストール時は触れないでください。
6. インストールが完了すると自動で再起動します。再起動時に USB メモリを抜きます。

______________________________________________________________________

## ステップ 3: 固定 IP 割り当てと疎通確認

1. **RTX1300 で MAC アドレスに固定 IP を割り当てる**

   - 対象マシンが本番セグメント（`192.168.200.0/24`）へ接続されたら、RTX1300 で MAC アドレスと固定 IP を紐付けます。
   - `preseed/late_command` で `/etc/dhcpcd.conf` を `duid` から `clientid`（MAC ベース）へ切り替えているため、MAC アドレス固定リースが確実に一致します。

2. **SSH ログインと受け入れ前提の確認**

   - 管理端末または `ml-gates` から次を実行し、鍵認証・パスワードなし `sudo`・ホスト名・`ath12k` ブラックリストを確認します。

   ```bash
   ssh gop@<machine-ip> '
     sudo -n true &&
     hostname &&
     cat /etc/modprobe.d/blacklist-ath12k.conf &&
     grep -E "^#?(duid|clientid)" /etc/dhcpcd.conf || true
   '
   ```

______________________________________________________________________

## preseed に含まれる主な設定と設計理由

| 設定箇所                                                       | 目的・背景                                                                                                                                                                                                                 |
| -------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `preseed/early_command` + `late_command` の `blacklist ath12k` | Qualcomm Wi-Fi 7（`ath12k`）搭載機で Debian インストーラーがカーネルパニックする問題を防ぐため、検出前にモジュールを止め、インストール後も `/etc/modprobe.d/blacklist-ath12k.conf` と `update-initramfs -u` で永続化する。 |
| `netcfg/get_hostname` / `netcfg/hostname` の `$$HOSTNAME$$`    | 1 本の USB で複数台に展開できるよう、ホスト名だけを Ventoy 起動時プロンプトで入力させる。                                                                                                                                  |
| `apt-setup/non-free-firmware boolean true`                     | NIC や各種ハードウェアのファームウェアを初期インストール時点から利用できるようにする。                                                                                                                                     |
| `passwd/root-login false` + `/etc/sudoers.d/90-gop`            | `root` 直接ログインを塞ぎつつ、`ml-gates` が `admin_user`（`gop`）経由で `pyinfra` デプロイを非対話実行できる前提を満たす。                                                                                                |
| `/etc/dhcpcd.conf` の `duid` → `clientid`                      | DHCPv4 クライアント識別子を DUID ではなく MAC アドレス基準にし、RTX1300 の MAC 固定 IP 割り当てを安定させる。                                                                                                              |

______________________________________________________________________

## 次のステップ

OS インストールと SSH 疎通確認が完了したら、[`docs/operator-setup.md`](operator-setup.md) の **「ステップ 4: 実 ML マシンの調査と受け入れ」** に進み、`provision/inventory_probe.py` でのハードウェア調査・`machines.yaml` への登録・`mlgatectl machine onboard` を実行してください。
