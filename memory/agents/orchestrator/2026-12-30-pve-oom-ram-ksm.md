# PVE ホスト OOM 対策（フレーバー RAM 上限 52 GiB + KSM 無効化）

## 1. 計画

### 背景
- `pve-4060-dual`（物理実効 62.01 GiB, Swap 0 B）で `4060-2`（`ram_gb: 56`）を VFIO GPU パススルー起動すると、ホスト空きが 1.10 GiB 程度しか残らず、空き 20% 未満で発動した `ksmtuned`（KSM）が VFIO ピン留めページを統合できないまま管理スラブ `ksm_rmap_item` を約 900 MiB 消費（`general_profit = -936,925,312` bytes）して空き 300 MiB まで逼迫、全コアビルド時のカーネルスラブ増加で OOM Killer が `kvm` プロセスを SIGKILL した。
- ユーザー決定: 案 1（52 GiB へ引き下げ）と案 2（`ksmtuned` 無効化）を採用。案 3（ZFS ARC 調整）は採用しない。

### 変更内容と公開インターフェース
1. `machines.yaml`:
   - `4060-1`: `ram_gb: 56` -> `52`
   - `4060-2`: `ram_gb: 56` -> `52`
   - `3070-1`: `ram_gb: 7` -> `6`（8 台同時起動で計 48 GiB に収める）
   - `3070-2`: `ram_gb: 14` -> `12`
   - `3070-4`: `ram_gb: 28` -> `24`
   - `3070-8`: `ram_gb: 56` -> `52`
   - `5070ti-1`: `48`（据え置き）
2. `provision/node_onboard/vfio.py`:
   - `configure_vfio(...)` の公開シグネチャは変更しない。
   - VFIO パススルー構成の一部として `ksmtuned` を冪等に無効化・停止し、`/sys/kernel/mm/ksm/run` に `2` を書き込んで既存 KSM ページを unmerge & 停止する（`systemctl disable --now ksmtuned >/dev/null 2>&1 || true` および `test -w /sys/kernel/mm/ksm/run && printf '2' > /sys/kernel/mm/ksm/run || true`）。
   - 再起動トリガ（`any_changed`）には含めない（即時反映・永続化とも再起動不要）。
3. ドキュメント:
   - `specs/10_machine_onboarding.md`（手順 3 に KSM 無効化を追記）
   - `CHANGELOG.md`（`## [Unreleased]` に追記）

### テスト観点
- `configure_vfio(...)` 実行時（設定変更あり・なし両方）に `systemctl disable --now ksmtuned` と `/sys/kernel/mm/ksm/run` への `2` 書き込みが実行されること。
- KSM 無効化のみでは不要な `update-initramfs` / `reboot` を引き起こさないこと（全 VFIO 設定一致時は `configure_vfio` が `False` を返すこと）。
- `machines.yaml` が既存の `tests/mlgate_adapters/test_config.py` で正常パースされること。

## 2. 実装・自己レビュー記録
- 段階 2: `tests/provision/test_node_onboard.py` に `test_configure_vfio_disables_ksmtuned_and_stops_ksm_without_reboot` を先行追加し red 確認。
- 段階 3: `machines.yaml` と `provision/node_onboard/vfio.py` を更新し、`just run` が green になったことを確認。
- 段階 4: `git diff` を全行確認。整理点なし、設計境界・冪等性・要求トレースすべて適合。
- 段階 5: `vfio.py` docstring、`specs/10_machine_onboarding.md`、`CHANGELOG.md` を同期。

