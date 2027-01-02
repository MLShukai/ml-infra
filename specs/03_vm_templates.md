# ゲスト VM テンプレート 仕様書（v2.2 叩き台）

最終更新: 2027-01-02
関連: `01_resources.md`（GPU 種別・3 階層ストレージ）／ `02_user_management_spec.md`（`/request`、`/clone`、ホーム直下マウント）／ `10_machine_onboarding.md`（ノード受け入れ）／ `11_remote_desktop.md`（`desktop` イメージ）

---

## 1. 方針

- 利用者にはゲスト VM 内の完全な `sudo`（`NOPASSWD: ALL`）を渡すため、OS パッケージの申請フローは設けない。必要なパッケージや Python ライブラリは各自の VM 内で自由に入れる
- `/request` から十数秒で起動できるよう、各単体 Proxmox ノードのシステムプール（`local-zfs`）上に **事前構築済みの VM テンプレート** を配置し、ZFS Linked Clone で複製する
- ベース OS は **Debian 13（Trixie、公式 Generic Cloud Image）** に統一する
- GPU ベンダー（`nvidia` / `amd`）は選択された Flavor の `gpus` から自動判定して対応テンプレートを選ぶ（現状 NVIDIA と AMD を 1 台に混載するノードはないため、ノードごとに必要なベンダーのテンプレートだけをビルドする）
- 個人のカスタムベース環境は、育てた停止中 VM のシステムディスク（`/`）を `/clone` で複製する運用で賄う

## 2. テンプレートの種類

| `image` 指定 | Proxmox 上のテンプレート名（予約 VMID） | 中身 |
|---|---|---|
| **`default`（既定）** | `tpl-debian-default-nvidia`（`9001`）<br>`tpl-debian-default-amd`（`9011`） | Debian 13 Generic Cloud Image に GPU ドライバ（`nvidia-smi` または `amd-smi` / `rocm-smi` が通る状態）、GPU 電力制限ヘルパー（`mlgate-gpu-power-limit`）、Docker Engine（GPU ランタイム設定済み）、`uv` 等の最小限の CLI ツールを入れたもの。**PyTorch などの上位ライブラリは入れない** |
| **`desktop`** | `tpl-debian-desktop-nvidia`（`9002`）<br>`tpl-debian-desktop-amd`（`9012`） | `default` の上に GNOME（Wayland）、仮想モニター EDID、GNOME Remote Desktop（RDP）、Sunshine、AMD iGPU 補助表示用の `firmware-amd-graphics`・`mesa-va-drivers`・`mesa-vulkan-drivers`、およびシャットダウン時 `amdgpu` クリーン解除ユニット（`mlgate-amdgpu-unbind.service`）を追加したもの（`11_remote_desktop.md`） |

※ 全 VM で GPU 電力制限と監視を確実に適用するため、ドライバ未導入の `raw` イメージ（旧 `9000`）は廃止した。

## 3. 各テンプレートの構成詳細

### 3.1 共通基盤（全テンプレート）

- Debian 13（Trixie、x86_64）、CPU タイプ `host`（ホスト物理 CPU 命令セットのパススルー：SSE4.2 / AVX2 等を有効化）、マシンタイプ `q35`、ファームウェア `OVMF`（UEFI）、VirtIO SCSI + `discard=on`（TRIM 有効）
- `cloud-init`（`datasource_list: [ NoCloud, ConfigDrive, None ]` に限定し不要なクラウドメタデータ探索を省略、`ssh_deletekeys: false` により同一 VM の再起動や Proxmox Cloud-Init `instance-id` 変化時に SSH ホスト鍵を保持）、GRUB 待機 0 秒（`GRUB_TIMEOUT=0`）、`qemu-guest-agent`、`openssh-server`（パスワード SSH ログイン無効・公開鍵認証のみ）
- ビルド効率化: `virt-customize --smp`（ホスト CPU 数に応じて最大 4 vCPU）と `default` 作業イメージからの `desktop` 差分ビルドを行い、外部リポジトリの `apt-get update` を統合する

### 3.2 `default` に入れる最小限のもの

1. **GPU ドライバとコンテナランタイム**
   - **`nvidia` 版**: NVIDIA 公式 Debian 13 リポジトリ（`cuda-keyring`）の open カーネルモジュール版ドライバ（`nvidia-open`、`nvidia-smi` 動作、`nvidia-persistenced` 有効化、GPU プロファイラ非特権許可 `NVreg_RestrictProfilingToAdminUsers=0`）＋ `nvidia-container-toolkit`
   - **`amd` 版**: Debian 13 標準カーネルの `amdgpu` ドライバ ＋ `firmware-amd-graphics` ＋ `rocm-smi` / `amd-smi`（Radeon AI PRO R9700 / RX 9060 XT で `amd-smi`・`rocm-smi` と `--device /dev/kfd --device /dev/dri` コンテナが動く構成、`render`・`video` グループ付与）
2. **Docker Engine**: 公式リポジトリの `docker-ce`、`docker-compose-plugin`
3. **最小限のツール**:
   - Python パッケージ管理: **`uv`**（`/usr/local/bin/uv`）
   - 基本 CLI: `git`、`git-lfs`、`curl`、`wget`、`tmux`、`vim`、`htop`、`nvtop`、`jq`、`rsync`、`unzip`、`build-essential`
   - ストレージマウント用: `cifs-utils`（`~/nas`・`~/datasets` マウント用）
   - GPU 電力制限: `/usr/local/sbin/mlgate-gpu-power-limit` ＋ VM 再起動時自動適用用 `mlgate-gpu-power-limit.service`
   - 監視用: `prometheus-node-exporter`（textfile collector 有効）＋ 1 分ごとに GPU 使用率・VRAM・温度・電力・電力上限を書き出す軽量 systemd timer（`04_status_spec.md`）

## 4. Cloud-Init ＋ QEMU Guest Agent による起動時構成とホーム直下マウント

日常の VM 操作で Proxmox ホストへの SSH（`cicustom` snippet ファイル転送）を必要とせず **Proxmox REST API だけで完結** させるため、標準 Cloud-Init パラメータと QEMU Guest Agent（テンプレート組み込み＋実行前に QGA `file-write` で最新同期する冪等ヘルパー `/usr/local/sbin/mlgate-guest-init`）を組み合わせて構成する。

1. **Proxmox 標準 Cloud-Init API パラメータ**:
   - 固定 IP（`ipconfig0: ip=192.168.201.x/22,gw=192.168.200.1`）、DNS（`nameserver: 192.168.200.1`）、ホスト名（`<username>-<slug>`）、初期ユーザー（`ciuser: <username>`）、登録済み全 SSH 公開鍵（`sshkeys`）を設定する（テンプレート側で既定の `debian` ユーザー作成は無効化しておく）
2. **VM 起動直後（Tailscale ACL 開放前）の QEMU Guest Agent 実行**:
   - **UID / GID の統一**: `<username>` アカウントとホームディレクトリの UID / GID をレジストリの `users.uid`（`20000`〜`59999`）に揃え、`sudo NOPASSWD: ALL` とグループ（`docker`、AMD では加えて `render`・`video`）を設定する
   - **GPU 電力制限の適用**: `machines.yaml`（ノード個別上書き > GPU 種別既定値）から解決した電力上限を `/etc/mlgate/power-limit.json` に原子的に書き出し、`/usr/local/sbin/mlgate-gpu-power-limit --apply` を即時実行する（以降の VM 内 `sudo reboot` 時も `mlgate-gpu-power-limit.service` が自動再適用する）
   - **ホーム直下（`~/`）への直接マウント**:
     - シンボリックリンクではなく本物のディレクトリとして `/etc/fstab` に登録してマウントする（未マウント時のローカルディスク誤書き込みを防ぐため、マウント前の空ディレクトリは読み取り専用属性にする）
     - **`~/fast`**: `extra_pools.fast` 由来の追加ディスク（`scsi1`）があれば、未フォーマット時のみ `mkfs.ext4` し、`/home/<username>/fast` にマウントして所有者を `<uid>:<uid>` にする
     - **`~/hdd`**: `extra_pools.hdd` 由来の追加ディスク（`scsi2`）があれば、未フォーマット時のみ `mkfs.ext4` し、`/home/<username>/hdd` にマウントして所有者を `<uid>:<uid>` にする
     - **`~/nas`・`~/datasets`**: `/root/.nas-credentials`（`0600`）を書き込み、`//192.168.200.3/nas` と `//192.168.200.3/datasets` を `uid=<uid>,gid=<uid>,_netdev,nofail,x-systemd.automount` 付きで `/home/<username>/nas`・`/home/<username>/datasets` にマウントする
   - **ホーム簡易ガイド（`~/README.txt`）の自動配置**: 各マウント処理の完了後、実マウント状態（`~/fast`・`~/hdd`・`~/nas`・`~/datasets` の利用可否）、イメージ種別（`default` / `desktop`）、GPU 電力制限の適用有無を反映したプレーンテキストのクイックガイドを `/home/<username>/README.txt`（`0644`、所有者 `<uid>:<uid>`）に原子的に書き出す（`cat ~/README.txt` で参照可能）
   - **SSH ホスト鍵の維持と識別子の固有化**: `/etc/cloud/cloud.cfg.d/99-mlgate-ssh-hostkeys.cfg`（`ssh_deletekeys: false`）を冪等に配置し、旧テンプレート由来の既存 VM を含め同一 VM の再起動で SSH ホスト鍵が再生成されないようにする。`/clone` 後の初回 `/start` 時のみ明示的に `/etc/machine-id` と SSH ホスト鍵を再生成して `sshd` を再読み込みする

## 5. 定期リビルドとパッケージ・セキュリティパッチの最新化

新規作成される VM に常に最新の Debian 13 パッケージ・セキュリティパッチ（`trixie-security` / `trixie-updates`）・GPU ドライバ・Docker・`uv`・ゲストスクリプトが適用されるよう、`ml-gate` が各 `active` ノードのテンプレートを無停止で定期再構築する。

1. **最新イメージ取得とセキュリティパッチ適用**:
   - リビルド時は Debian 公式 `trixie/latest/SHA512SUMS` で最新 Cloud Image を照合し、差分がある場合のみ一時ファイルへダウンロード・SHA-512 検証のうえ原子的に置換する
   - `virt-customize` 内で `apt-get dist-upgrade`（非対話・既存設定保持）を実行してカーネルおよび全 OS パッケージへセキュリティパッチを適用し、最新カーネル向けに NVIDIA DKMS モジュールを再ビルドしたうえで `apt-get autoremove -y --purge` と `apt-get clean` を行う
2. **ZFS Linked Clone 下での無停止世代ローテーションと自動 GC**:
   - 既存 VM が参照している旧テンプレートは ZFS Linked Clone の依存関係により即時削除できないため、予約 VMID 帯（`9000`〜`9099`）の未使用 VMID へ新世代テンプレート（`tpl-debian-<image>-<vendor>-<YYYYMMDD-HHMMSS>`）を先に完全構築する
   - 全対象テンプレートのビルド成功後、短時間の排他ロック内でノードのアクティブ VMID マッピングと `nodes.templates_rev` を原子的に切り替える（以降の `/request` は自動的に新世代テンプレートを使用）。ビルド途中で失敗した場合は作りかけの VMID だけを破棄し、既存テンプレートを無傷のまま維持する
   - 切替後、`zfs list -H -o origin` で依存クローンが 0 件になった旧管理テンプレート（`tpl-debian-*`）のみを自動で `qm destroy` 回収する。参照中の旧テンプレートは既存 VM の `/destroy` 後に次回リビルドで自動回収される
3. **スケジュール・運用制御**:
   - 本番（`config/prod.toml`）では `[templates] auto_rebuild_enabled = true`・`rebuild_hour_utc = 19`（JST 04:00 台）とし、開発・試験環境（`dev` / `test`）では既定 `false` とする
   - リビルド間隔は `/config` の `templates.rebuild_interval`（既定 `7d`、`global` / `node` スコープ、`0` で無効化可能）で調整できる
   - 10〜30 分かかる SSH / `virt-customize` は `mutation_lock` の外で 1 ノードずつ順次実行するため、リビルド中も Discord コマンドや定期監視を止めない。緊急パッチ時は `mlgatectl node rebuild-templates <node>`（または `--all`）で即時実行できる
