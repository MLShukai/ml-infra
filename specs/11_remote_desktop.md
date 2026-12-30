# リモートデスクトップ（v2.2 叩き台）

最終更新: 2026-12-30
関連: `02_user_management_spec.md`（`/request`、`/desktop`）／ `03_vm_templates.md`（`desktop` テンプレート）

---

## 1. 方針

- 普段の機械学習・開発は軽快な `default` イメージ（SSH のみ）を使い、VRChat・Resonite・3D 描画や GUI ツールが必要なときだけ `/request <flavor> [duration] image:desktop` でデスクトップ入り VM を立ち上げる
- 物理ホストを共有していた旧方式と異なり、**1 つの VM が丸ごと利用者専用かつ VFIO で物理 GPU を直接握っている** ため、ホスト側のターゲット切り替えやポート開閉は不要になる。1 台のマルチ GPU ノード上で複数の利用者がそれぞれ別の GPU を使って同時にリモートデスクトップを動かすこともできる
- 接続手段は同じ GNOME（Wayland）画面を映す 2 系統を用意する
  - **RDP（GNOME Remote Desktop）**: Windows / macOS の標準・公式クライアントでそのまま繋げる一般作業用（`3389/tcp`）
  - **Sunshine（Moonlight クライアント）**: GPU ハードウェアエンコード（NVIDIA NVENC / AMD VAAPI・AMF）による低遅延・3D 用（`47984, 47989, 47990, 48010/tcp`、`47998〜48000/udp`）

## 2. 利用者から見た流れ

1. Discord で `/request 5070ti-1 2d image:desktop` を実行する
2. VM が初回作成・起動すると、固定 IP（例: `192.168.201.12`）と **初期パスワード** が DM で届く（以降の `/start`・`/restart` ではパスワードを変更せず、既存のパスワードをそのまま維持する）
3. ML 専用 Tailnet につながっていれば、Subnet Router 越しに固定 IP へ直接アクセスできる
   - **RDP**: `192.168.201.12:3389` に自分のユーザー名とパスワードで接続する
   - **Sunshine**: Moonlight アプリに `192.168.201.12` を追加し、初回だけ `https://192.168.201.12:47990`（パスワードでログイン）で PIN ペアリングを行う。VM を `/shutdown` してもディスクが残るため、次回 `/start` 時は再ペアリング不要でそのまま繋がる
4. パスワードを忘れた・変更したいときは `/desktop <vm>` を実行して再発行する

## 3. ゲスト VM テンプレート（`desktop`）の仕組み

- **仮想モニター（ヘッドレス描画）**: パススルーされた GPU に物理モニターが刺さっていなくても高解像度で Wayland セッションが立ち上がるよう、テンプレート内に仮想 EDID と DRM カーネルオプション（NVIDIA / AMD それぞれのヘッドレス出力設定）を組み込んでおく。物理ダミープラグは不要とする
- **ディスプレイ用 GPU の固定（`desktop_display_pci`）**: ノード定義に `desktop_display_pci` がある場合、Proxmox の `hostpci` 順序を「計算優先 GPU を先頭（`cuda:0`）・ディスプレイ用 GPU を末尾」に統一し、`mlgate-desktop-init` がゲスト PCI バス（`/sys/bus/pci/devices` の BDF 昇順）からディスプレイ用 GPU を特定する
  - **補助 iGPU（例: RTX 5070 Ti 機の Ryzen 7 8700G / Radeon 780M）**: `image: default` では渡さず、`image: desktop` 時のみ末尾に追加パススルーする。ゲスト内では `mlgate-virtual-display` を iGPU 側に固定し、`61-mlgate-mutter-gpu.rules`（iGPU へ `mutter-device-preferred-primary`、dGPU へ `mutter-device-ignore`）、`nvidia-drm modeset=0`、Mesa GLX/EGL 既定化（`~/.config/environment.d/60-mlgate-display-gpu.conf`）、Sunshine の `encoder = vaapi`＋対象 render ノード指定を適用することで、5070 Ti を計算（CUDA）専用（VRAM 消費ゼロ）に保つ。また、AMD iGPU の再起動リセット対策として `mlgate-amdgpu-unbind.service`（`Before=display-manager.service`）によりシャットダウン時に GDM 停止後に `amdgpu` をクリーンに `unbind` する
  - **マルチ GPU 機の一部をディスプレイ用に指定（例: RTX 4060 x2 機の PCIe x4 接続側）**: `default` / `desktop` ともに高速側（PCIe x8 側）が先頭（`cuda:0`）・x4 側が末尾となり、`image: desktop` 時は x4 側へ仮想ディスプレイと `mutter-device-preferred-primary`、x8 側へ `mutter-device-ignore` を適用する
- **自動ログインとセッション起動**: VM 起動時に Cloud-Init / QEMU Guest Agent が利用者を GDM 自動ログインに設定して GNOME セッションを立ち上げる。VM の初回作成時（および明示的な `/desktop <vm>` 実行時）のみランダム生成したパスワードを `grdctl`（RDP）と Sunshine に設定し、以降の `/start` や再起動では VM 内のパスワードを変更しない
- **セキュリティ**: Tailscale ACL により、その VM が `running` の間も **所有者本人（と管理者）以外の Tailnet メンバーからはその VM の IP（`3389` や Sunshine ポートを含む全ポート）へパケットが届かない**。さらに VM 作成時にランダム生成するパスワードによる認証を組み合わせる二重防御とする
- **中に入れる主なソフト**: `gdm3`、GNOME 最小構成（`gnome-session`、`gnome-shell`、`nautilus`、`gnome-terminal`）、`gnome-remote-desktop`、`gnome-keyring`、Sunshine、`firefox-esr`、AMD iGPU 補助表示用の `firmware-amd-graphics`・`mesa-va-drivers`・`mesa-vulkan-drivers`、Steam 導入に必要な 32bit グラフィックライブラリ一式
