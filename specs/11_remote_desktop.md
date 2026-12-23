# リモートデスクトップ（v2.2 叩き台）

最終更新: 2026-12-16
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
2. VM が起動すると、固定 IP（例: `192.168.201.12`）と **今回の起動専用の一時パスワード** が DM で届く
3. ML 専用 Tailnet につながっていれば、Subnet Router 越しに固定 IP へ直接アクセスできる
   - **RDP**: `192.168.201.12:3389` に自分のユーザー名と一時パスワードで接続する
   - **Sunshine**: Moonlight アプリに `192.168.201.12` を追加し、初回だけ `https://192.168.201.12:47990`（一時パスワードでログイン）で PIN ペアリングを行う。VM を `/shutdown` してもディスクが残るため、次回 `/start` 時は再ペアリング不要でそのまま繋がる
4. パスワードを確認・再発行したいときは `/desktop <vm>` を実行する

## 3. ゲスト VM テンプレート（`desktop`）の仕組み

- **仮想モニター（ヘッドレス描画）**: パススルーされた GPU に物理モニターが刺さっていなくても高解像度で Wayland セッションが立ち上がるよう、テンプレート内に仮想 EDID と DRM カーネルオプション（NVIDIA / AMD それぞれのヘッドレス出力設定）を組み込んでおく。物理ダミープラグは不要とする
- **自動ログインとセッション起動**: VM 起動時に Cloud-Init / QEMU Guest Agent が利用者を GDM 自動ログインに設定して GNOME セッションを立ち上げ、ランダム生成した一時パスワードを `grdctl`（RDP）と Sunshine に設定する
- **セキュリティ**: Tailscale ACL により、その VM が `running` の間も **所有者本人（と管理者）以外の Tailnet メンバーからはその VM の IP（`3389` や Sunshine ポートを含む全ポート）へパケットが届かない**。さらに起動のたびに一時パスワードを更新する二重防御とする
- **中に入れる主なソフト**: `gdm3`、GNOME 最小構成（`gnome-session`、`gnome-shell`、`nautilus`、`gnome-terminal`）、`gnome-remote-desktop`、Sunshine、`firefox-esr`、Steam 導入に必要な 32bit グラフィックライブラリ一式
