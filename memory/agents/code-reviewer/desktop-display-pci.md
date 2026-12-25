# desktop-display-pci レビュー（再レビュー）

## verdict: approve

## must-fix
なし（初回レビューの全 6 件が適切に修正されたことを確認）

## should-fix
なし（初回レビューの全 6 件が適切に修正されたことを確認）

## nit
なし（初回 nit #1〜#3 反映済み、nit #4 の FIFO ブロック挙動は厳密 FIFO・飢餓防止のため意図的維持として合意）

## 確認サマリ
- `vfio.py` / `proxmox/client.py`: 同一スロットでも `(slot, vendor)` 一致かつ display (`03xx`) / audio (`0403`) クラスのみを許可する修正により、Ryzen 7 8700G の `1022:*` USB xHCI / PSP / ACP 等が `vfio-pci` へバインドされず IOMMU 汚染も検出されることを確認。
- `scripts.py` / `mlgate-desktop-init.sh`: `mlgate-amdgpu-unbind.service` の `Before=display-manager.service gdm.service gdm3.service systemd-user-sessions.service`、差分更新＋`systemctl enable --now`、`sunshine.conf` の VAAPI→NVIDIA 復帰クリーンアップ＆原子的書き換え、`systemctl --user set-environment / unset-environment` 同期、単一 Python 出力（`END` 番兵付き）読み取り、`nvidia_drm` reload 失敗警告を確認。
- `mlgate-virtual-display.sh`: `target_pci` 指定時の早期ブート待機ループと非対象カードの `detect` リセットを確認。
- `proxmox/client.py` / `onboard.py`: `gpu_types` による計算用 GPU ベンダー絞込み（dGPU 欠損時の iGPU 誤認防止）および補助 `desktop_display_gpu` と計算用 GPU の IOMMU グループ重複拒否を確認。
- `scheduler.py` / `usecases/vms.py`: `node.desktop_display_pci` を唯一の宣言元とし `normalize_pci_address` へ統一、`desktop_control` の `assigned_infos` 欠損ガードを確認。
- テスト: 本番セグメント IP 除去、`dispatch_queue`・`image="default"`・8700G 同スロット USB・dGPU 欠損・補助 GPU IOMMU 重複・VAAPI→NVIDIA 戻し・`conftest.py` 重複解消を確認。

## 検証結果
- just run: pass（pre-commit 全フック pass、pytest 489 passed / 10 skipped、pyright 0 errors）
