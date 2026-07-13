# JADER Research Environment

PMDA の副作用データベース **JADER** を使った医薬品安全性(ファーマコビジランス)研究のための再現可能な開発環境です。**uv + DuckDB + marimo** をコアに、Claude Code / marimo-pair でのエージェント・ペアプロにも対応します。低コスト(基本無料)・ローカル完結・Apple Silicon 対応。

> ⚠️ **データは含まれていません。** JADER の CSV は各自 [PMDA](https://www.pmda.go.jp/) から取得し、`data/` に置いてください。データファイルと `jader.duckdb` は `.gitignore` 済みでコミットされません。

## 構成

```
.devcontainer/
  devcontainer.json     # GHCR不要。Dockerfileから各自ビルド(後でGHCR pullに切替可)
  Dockerfile            # Debianベース + uv + jq。Node不要、arm64/amd64両対応
  postCreate.sh         # uv sync + Claude Code(native) + marimo-pair
pyproject.toml          # duckdb / polars / pandas / scipy / statsmodels / marimo / altair
src/jader_etl.py        # cp932→DuckDB、正規化ビュー、ROR/PRR計算(CLI + ライブラリ)
notebooks/ror_analysis.py  # marimoリアクティブノート(医薬品×有害事象を選ぶとROR/PRR即計算)
tests/                  # 合成データによるETL+統計のテスト(JADERデータ不要)
data/                   # JADERのZIP/CSV/duckdbを置く(gitignore)
.github/workflows/ci.yml   # ruff + pytest
.github/workflows/devcontainer-ghcr.yml.disabled  # GHCRビルド(無効化状態で同梱)
```

## 使い方

### 1. コンテナを開く

VS Code で「Reopen in Container」、または CLI:

```bash
devcontainer up --workspace-folder .
```

初回は Dockerfile のビルド + `uv sync` が走ります(uv なので依存インストールは速い)。

### 2. JADER を取得して DuckDB を構築

ダウンロードは手動です(PMDA のページは利用規約への同意と画像認証を経る設計のため、
自動化スクリプトは意図的に用意していません):

1. [PMDA「データセットのダウンロードページ」で提供する情報について](https://www.pmda.go.jp/safety/info-services/drugs/adr-info/suspected-adr/0004.html)
   で利用規約・注意事項を確認し、「yes」でダウンロードページへ
2. 画像認証を入力して CSV(ZIP)を取得し、`data/` に置く
   (ファイルは `demoCCYYMM-n` のようにテーブルごと・分割で配布されます)

```bash
# ZIP でも展開済みフォルダでも可。複数に分かれていればまとめて渡す
uv run python -m src.jader_etl --input data/xxxx.zip --db data/jader.duckdb
uv run python -m src.jader_etl --input data/a.zip data/b.zip --db data/jader.duckdb
```

DEMO/DRUG/HIST/REAC を cp932→UTF-8 で取り込み(分割ファイルは自動連結)、
症例単位の正規化ビューを作成します。

### 3. marimo で解析

```bash
uv run marimo edit notebooks/ror_analysis.py
```

医薬品(一般名)と有害事象を選ぶと、2×2 分割表・**ROR**(95%CI)・**PRR**・χ² が
リアクティブに再計算され、シグナル判定が表示されます。

### 4. (開発)lint / テスト

```bash
uv run ruff check .
uv run pytest
```

テストは合成データで完結するため JADER データは不要です(CI でも同じものが走ります)。

### 5. Claude Code / marimo-pair で対話型解析(基本ワークフロー)

データ解析は **marimo-pair スキルを使った対話型のペアプロで進める想定**です。
ノートブックを手で編集するだけでも解析できますが、探索的な集計・可視化の
試行錯誤はエージェントとの対話で回すのが基本の進め方です。

Claude Code と marimo-pair スキルは `postCreate` で導入済みです
(スキルは `~/.claude/skills` に入るため、リポジトリに差分は出ません)。

1. 初回のみ `claude` を実行し、各自のアカウントで認証する
   (認証情報はイメージに焼かれません)
2. marimo を起動する: `uv run marimo edit notebooks/ror_analysis.py`
3. 別ターミナルで `claude` を起動し、やりたい解析を日本語で依頼する。
   marimo が起動していれば marimo-pair が実行中のノートブックセッションに接続し、
   セルの追加・編集と実行結果の確認を対話しながら進められます。

postCreate でスキルの導入に失敗した場合(ネットワーク等)は手動で入れ直せます:

```bash
uvx deno -A npm:skills add marimo-team/marimo-pair -g -a claude-code -y
```

## 手法メモ(シグナル検出)

- **ROR** = ad/bc、SE(lnROR)=√(1/a+1/b+1/c+1/d)、95%CI = exp(lnROR ± 1.96·SE)
- **PRR** = [a/(a+b)] / [c/(c+d)]、χ² は Pearson(連続補正なし)
- 症例の重複は **distinct 識別番号** で処理(2×2 は症例単位)
- シグナル判定: `a≥3 かつ ROR の 95%CI 下限>1`(ROR基準)/ `a≥3 かつ PRR≥2 かつ χ²≥4`(PRR基準)
- **注意**: これは探索的シグナル検出であり、因果関係を示すものではありません。
  SOC 単位の集計や IC/EBGM 等への拡張、MedDRA/J のライセンス要否は研究設計に応じて検討してください。

### 重複についての注意(既知の限界)
JADER の識別番号は配布時点で最新状態に集約済み(1 識別番号 = 1 症例)なので、FAERS の
CASEID のような「同一症例の複数版から最新を選ぶ」処理は不要です。一方、PMDA の readme が
明記するとおり、**同一の症例が複数の報告者から別々の識別番号で重複掲載される**ことがあります
(後発品各社がそれぞれ自社製品として報告するケース等)。これは識別番号では除去できず名寄せが
必要で、文献上も困難とされます。**既定では除去せず、`dedup=True` で被疑薬解析の感度分析
として代表 1 件に畳めます**(決定論キーによる非破壊フラグ。手法の根拠・引用文献は
[`docs/ETL/README.md`](docs/ETL/README.md) 参照)。

### 列名について

JADER の列名は日本語かつ表記ゆれ(全角括弧など)があります。`src/jader_etl.py` は
列名を候補リストから解決し、見つからない場合は実際の列一覧を添えて明示的に失敗します。
配布バージョンで列名が異なる場合は `COLUMN_CANDIDATES` に追記してください。

## 後で GHCR pull 運用に切り替える

1. `.github/workflows/devcontainer-ghcr.yml.disabled` を `.yml` にリネームして push(main への push で arm64/amd64 をビルドし GHCR へ)
2. `.devcontainer/devcontainer.json` の `"build"` をコメントアウトし、`"image": "ghcr.io/OWNER/jader-research:latest"` を有効化
3. パッケージを public にすれば認証なしで pull 可能

イメージに焼くのはツール類のみ。**JADER データ・DuckDB・各自の認証情報は焼きません。**

## ライセンス / データの扱い

コードは [MIT License](LICENSE) です。JADER データの取得・利用は PMDA の利用条件に従ってください。
本リポジトリはデータを再配布しません(データと DuckDB は gitignore 済み)。
