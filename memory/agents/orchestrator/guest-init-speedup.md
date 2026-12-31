# PR 2: ゲスト初期化・GPU 電力制限スクリプトの高速化 (`guest-init-speedup`)

## 段階 1: 計画

### 目的
`/request`・`/start`・`/restart` で毎回 QGA 経由実行される `mlgate-guest-init.sh` および `mlgate-gpu-power-limit.sh` の冗長な走査・プロセス起動・直列実行を削減する。`mlgate-guest-init.sh` は実行前に QGA `file-write` で自動同期されるため、テンプレート再構築なしでも本番デプロイ直後から即効する。

### 公開インターフェース
- `provision/node_onboard/mlgate-guest-init.sh`:
  - CLI 契約（`--json-stdin`）・JSON 入力スキーマ・生成ファイル・マウント仕様・`mount_extra_ext4` / `write_home_guide` 関数シグネチャは不変。
  - Proxmox QGA `file-write` 上限（base64 60 KiB）を維持。
- `provision/node_onboard/mlgate-gpu-power-limit.sh`:
  - CLI 契約（`--apply`, `--enforce --json-stdin`）および `--enforce` の JSON 出力スキーマは不変。

### 実装ステップ
1. `provision/node_onboard/mlgate-guest-init.sh`:
   - ユーザー/グループ同期時、UID/GID の変更が発生したか `HOME_DIR` の所有者（`stat -c %u:%g`）が `${TARGET_UID}:${TARGET_UID}` と異なる場合のみ `find "$HOME_DIR" -xdev -not -uid "$TARGET_UID" ...` を実行する（2 回目以降の `/start`・`/restart` での大規模ホーム走査を回避）。
   - `/etc/sudoers.d/90-mlgate-user` が既に期待内容かつ `0440` の場合は `visudo` と再作成をスキップする。
   - 補助グループ（`docker`, `render`, `video`）のうち未所属のものだけを 1 回の `usermod -aG` にまとめて付与する。
   - `upsert_fstab` で `/etc/fstab` に同一エントリが既に存在する場合は Python 起動・ファイル書き換えをスキップし、実際に変更があったときのみ `FSTAB_CHANGED=1` を立てて `systemctl daemon-reload` を実行する。
2. `provision/node_onboard/mlgate-gpu-power-limit.sh`:
   - `--apply` モードで各 GPU の現在電力上限が既に目標値（`TOLERANCE_W` 以内）であれば `apply_limit` をスキップする。
   - `--apply` / `--enforce` で複数 GPU へ電力上限を書き込む際、`ThreadPoolExecutor` で並列適用する（8 GPU ノードでの直列待ちを解消）。

### テスト観点
- `tests/provision/test_node_onboard.py`:
  - `mlgate-guest-init.sh` のホーム所有権整合ロジック: UID/GID が一致済みで `HOME_DIR` 所有者も一致している再起動時は `find` をスキップし、UID 変更時または `HOME_DIR` 所有者不一致時は `find` を実行すること。
  - `mlgate-guest-init.sh` の `upsert_fstab`: 既存と同一エントリなら `/etc/fstab` を書き換えず `FSTAB_CHANGED=0` のまま、差分があるときだけ原子的更新して `FSTAB_CHANGED=1` にすること。
  - `mlgate-gpu-power-limit.sh`: `--apply` が既に目標値（±1W）の GPU に対して `nvidia-smi -pl` をスキップし、未達 GPU のみ並列適用すること。
  - 既存の QGA 60 KiB 上限テスト・ext4 フォーマットテスト・`write_home_guide` テスト・drifts/tamper テストがすべて通過すること。

### リスクと緩和策
- 初回起動時の Cloud-Init ユーザー（通常 UID 1000）: `cur_uid != TARGET_UID` により確実に `find` が実行される。また `HOME_DIR` 所有者も検査するため、手動で UID のみ変更されたエッジケースも拾える。
- `ThreadPoolExecutor` 並列適用時のエラー順序: GPU インデックス順（`pending` / `gpus` の順序）を保ってエラー・結果を集約する。

## 段階 2: テスト実装
- `tests/provision/test_node_onboard.py` に `upsert_fstab` の変更検知・`sync_home_ownership` の `find` スキップ・`mlgate-gpu-power-limit --apply` の既一致 GPU スキップを検証するテスト 3 件を追加し、実装前に全件 red になることを確認。

## 段階 3: 機能実装
- `provision/node_onboard/mlgate-guest-init.sh` のホーム所有権整合スキップ、sudoers/fstab 変更検知、補助グループ一括追加、条件付き `systemctl daemon-reload` を実装。
- `provision/node_onboard/mlgate-gpu-power-limit.sh` の `--apply` 既一致 GPU スキップおよび `ThreadPoolExecutor` 並列適用を実装。
- `bash -n` および `just run`（675 passed, pyright 0 errors）通過。

## 段階 4: リファクタリング・自己レビュー
- `git diff provision/` を通し確認。エッジケース（初回 Cloud-Init UID 1000、固定文字列 `grep -Fxq`、並列実行時の決定的な結果順序、QGA 60 KiB 上限）すべて問題なし。追加の整理点なし。

## 段階 5: ドキュメント
- `CHANGELOG.md` の `## [Unreleased]` に変更点を追記。
