#!/usr/bin/env bash
# devcontainer 作成後に一度だけ走るセットアップ。
# ネットワーク等で一部が失敗しても全体は止めない方針(|| true)。
set -uo pipefail

echo "==> [1/3] uv sync (Python 環境を pyproject.toml / uv.lock から再現)"
# .venv は名前付き volume(devcontainer.json 参照)。初回は root 所有で作られるため、
# uv が書き込めるよう vscode に所有権を移す(2 回目以降は書込可なので何もしない)。
if [ -d .venv ] && [ ! -w .venv ]; then
  echo "    .venv volume の所有権を vscode に設定"
  sudo chown "$(id -u):$(id -g)" .venv
fi
uv sync

# --- Claude Code (ネイティブインストーラ / Node 不要) ----------------------
# 認証はイメージに焼かない。各自が初回 `claude` 実行時にブラウザ or API キーで行う。
if command -v claude >/dev/null 2>&1; then
  echo "==> [2/3] Claude Code は既にインストール済み"
else
  echo "==> [2/3] Claude Code をインストール(ネイティブ, ~/.local/bin/claude)"
  curl -fsSL https://claude.ai/install.sh | bash \
    || echo "WARN: Claude Code のインストールをスキップ(ネットワーク/権限を確認)。後で手動可。"
fi

# --- marimo-pair スキル (Agent Skills 標準 / uv 同梱の deno 経由で Node 不要) --
# インストーラは upstream (marimo-team) 推奨の npm `skills` CLI。`gh skill` は postCreate
# 時点で gh 未認証のため非対話で失敗する。`npx` は Node が要るのでこのイメージでは不可。
# -y/-a: 非対話実行(エージェント選択プロンプトで止まらない)。
# -g: ~/.claude/skills に入れる(bind mount されたリポジトリに差分を出さない)。
echo "==> [3/3] marimo-pair スキルをインストール"
uvx deno -A npm:skills add marimo-team/marimo-pair -g -a claude-code -y \
  || echo "WARN: marimo-pair のインストールをスキップ。後で 'uvx deno -A npm:skills add marimo-team/marimo-pair -g -a claude-code -y' で可。"

cat <<'EOF'

============================================================
 セットアップ完了。次の一歩:

  1) PMDA から JADER の CSV(ZIP)を取得し data/ に置く
     https://www.pmda.go.jp/ の副作用データベース(JADER)ページ
     ※データはリポジトリに含めません(各自で取得)

  2) DuckDB を構築(ZIP でも展開済みフォルダでも可):
     uv run python -m src.jader_etl --input data/xxxx.zip --db data/jader.duckdb

  3) marimo で解析(ROR/PRR がリアクティブに動きます):
     uv run marimo edit notebooks/ror_analysis.py

  Claude Code を使う場合は初回のみ:  claude   → 画面の指示で認証
============================================================
EOF
