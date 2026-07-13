# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## リポジトリ概要

PMDA の副作用データベース **JADER** を使ったファーマコビジランス研究環境。
uv + DuckDB + marimo がコア。ドキュメント・コメント・コミットメッセージは日本語。

**JADER データは絶対にコミットしない。** `data/` は gitignore 済みで、CSV/ZIP/DuckDB は
各自が PMDA から取得する前提。テストは合成データで完結するため実データ不要。

**PMDA からの自動ダウンロードは実装しない。** ダウンロードページは利用規約への同意と
画像認証(CAPTCHA)を経る設計で、これを迂回するスクリプトは作らない(README に手動手順あり)。

## コマンド

```bash
uv sync                      # 依存インストール(uv.lock から再現)
uv run ruff check .          # lint(I/UP/B/SIM 有効)
uv run pytest                # 全テスト
uv run pytest tests/test_jader_etl.py::test_compute_signal_expected_values  # 単一テスト

# ETL(JADER の ZIP または展開済みフォルダ → DuckDB)
uv run python -m src.jader_etl --input data/xxxx.zip --db data/jader.duckdb

# 解析ノートブック
uv run marimo edit notebooks/ror_analysis.py
```

## アーキテクチャ

実質1モジュール構成。`src/jader_etl.py` が ETL・統計・CLI をすべて担い、
`notebooks/ror_analysis.py`(marimo)がその薄い UI。

**データフロー:**
cp932 の 4 CSV(DEMO/DRUG/HIST/REAC)→ pandas チャンク読み(全列 str)→
DuckDB テーブル `demo/drug/hist/reac` → 正規化ビュー `v_case` / `v_case_drug` /
`v_case_event` → 2×2 分割表 → ROR(95%CI)/ PRR / Pearson χ² → シグナル判定。

**守るべき不変条件(変更時はテストが落ちる):**

- **2×2 の母集団は常に `v_case`(DEMO 由来の distinct 識別番号)。** DRUG/REAC にしか
  現れない識別番号は除外する。これを崩すと `d` が負になりうる
  (`screen_drug` の CTE が `v_case` と JOIN しているのはこのため)。
- **統計ロジックは2系統ある:** `compute_signal`(スカラー、単一ペア)と
  `_add_stats`(polars ベクトル化、`screen_drug` の一括スクリーニング用)。
  式を変えるときは**両方**を揃える。一致は `test_screen_drug_matches_compute_signal` が担保。
- **値の正規化ロジックも2系統ある(揃える):** 薬剤名/PT の比較用正規化は
  スカラー `_normalize`(クエリ文字列用)と polars 式 `_normalize_value_expr`
  (dedup キー構築・`v_case_*_norm` 構築用)の2実装。**両方**を揃えること
  (食い違うと dedup 照合が壊れる)。一致は `test_normalize_scalar_matches_expr` が担保。
- **列名はハードコードしない。** JADER の列名は日本語かつ表記ゆれ(全角括弧など)があるため
  `COLUMN_CANDIDATES` から `resolve_column`(NFKC 正規化 → 完全一致 → 部分一致)で解決し、
  見つからなければ実列名を添えて**明示的に失敗**させる。黙ってスキップしない
  (0 行 CSV も ValueError にするのが同じ方針)。
- **重複処理に「報告回数」を使わない。** JADER の識別番号は配布時点で最新に集約済み
  (1 識別番号 = 1 症例)。FAERS の CASEID/最新版採用に相当する処理は JADER には不要かつ不可能。
  「報告回数」は版番号ではなく通算報告回数という属性値。過去に最新版フィルタを実装したが
  前提が誤りだったため撤去済み(モジュール docstring の「重複についての注意」に経緯あり)。
  なお報告者違いの別識別番号による重複には、決定論キー(性別+年齢層+被疑薬成分集合+
  PT集合+8桁発現日 完全一致)で束ねる**非破壊フラグ**(`v_case_dupgroup`/`v_case_dedup`)を
  追加した。これは**被疑薬解析専用の感度分析**(`compute_signal`/`screen_drug` の
  `dedup=True`)であり、既定の `v_case` は不変(「報告回数を使わない」不変条件も維持)。
  `dedup=True` の 2×2 照合は正規化名の `v_case_drug_norm`/`v_case_event_norm` を使い、
  キーの束ね方と揃える(表記ゆれで統合された代表症例が生値照合から脱落しない)。
  詳細・根拠・引用文献は `docs/ETL/README.md`。
- **CLI の DB 構築はアトミック。** `.building` 一時ファイルに構築してから `replace`。
  症例は累積配布で重複しうるため、集計は必ず distinct case_id 単位。

**marimo ノートブックの注意:** データ解析は marimo-pair スキル(postCreate で
`~/.claude/skills` に導入済み)で実行中の marimo セッションに接続し、対話的に進めるのが
基本ワークフロー(手順は README の「Claude Code / marimo-pair」参照)。
`notebooks/ror_analysis.py` は marimo 生成ファイル。
セル間の依存はセル関数の引数名で決まるので、セル内で新しい名前(例: `etl`)を使うときは
関数シグネチャにも追加すること。選択肢などの定数は `etl.INVOLVEMENT_VALUES` のように
`src/jader_etl.py` 側を参照する(重複定義しない)。

## バージョンピンの同期

uv のバージョンは 2 箇所で固定しており、上げるときは両方揃える:
`.devcontainer/Dockerfile`(`ghcr.io/astral-sh/uv:X.Y.Z`)と
`.github/workflows/ci.yml`(`setup-uv` の `version:`)。

devcontainer feature のダイジェストは `.devcontainer/devcontainer-lock.json` で固定している。
`github-cli:1` を上げるときは手で digest を書き換えず、`devcontainer upgrade --workspace-folder .`
で lock を再生成する(手編集だと integrity と不整合になりうる)。

## devcontainer の設計方針

- **Node を入れない。** marimo-pair スキルは `uvx deno -A npm:skills ...` で導入する
  (`npx` は使えない)。`gh`(GitHub CLI)は devcontainer feature
  (`ghcr.io/devcontainers/features/github-cli`)で導入するが、postCreate 時点では
  未認証なので `gh` を使う自動処理(`gh skill` 等)は不可。各自が初回に `gh auth login` する。
- Python パッケージはイメージに焼かず `postCreate.sh` の `uv sync` で入れる
  (依存変更でイメージ再ビルド不要)。認証情報・データもイメージに焼かない。
- **`.venv` は名前付き volume に隔離する**(`devcontainer.json` の `mounts`)。リポジトリは
  bind mount なので、これが無いとコンテナ(Linux)の venv がホスト(macOS)の `.venv` を
  上書きして両 OS 非互換になる。volume は初回 root 所有なので postCreate で vscode に chown。
  この mount を外してはいけない。
- `.github/workflows/devcontainer-ghcr.yml.disabled` は GHCR プリビルドへの
  切り替え用(手順は README 参照)。
