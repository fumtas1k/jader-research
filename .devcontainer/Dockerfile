# syntax=docker/dockerfile:1

# Microsoft の devcontainer 標準ベース。非root ユーザ(vscode)、git、curl、sudo 等を同梱。
# arm64(Apple Silicon)/ amd64 両対応のマルチアーキイメージです。
FROM mcr.microsoft.com/devcontainers/base:debian-12

# タイムゾーンを日本(Asia/Tokyo)に固定。tzdata の対話プロンプトを避けるため先に設定。
ENV TZ=Asia/Tokyo

# marimo-pair が必要とする jq、日本語ロケール(ja_JP.UTF-8)、tzdata を追加
# (bash / curl はベースに同梱済み)。日付・メッセージ等を日本語/JST にする。
RUN DEBIAN_FRONTEND=noninteractive apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        jq locales tzdata \
    && sed -i -E 's/^# (ja_JP\.UTF-8 UTF-8)/\1/' /etc/locale.gen \
    && locale-gen \
    && locale -a | grep -qiE '^ja_JP\.utf-?8$' \
    && ln -sf /usr/share/zoneinfo/Asia/Tokyo /etc/localtime \
    && echo "Asia/Tokyo" > /etc/timezone \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# 生成済みの日本語ロケールを既定にする(LC_ALL はあえて固定しない。個別上書きを許すため)
ENV LANG=ja_JP.UTF-8
ENV LANGUAGE=ja_JP:ja

# uv を公式イメージからコピー(uv 自身がバイナリ1個で完結)。
# 再現性のためバージョンをピン留め。更新時はタグを上げて動作確認する。
COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /uvx /bin/

# uv 管理 Python / プロジェクト venv / Claude Code / uv tool はここに入る
ENV PATH="/home/vscode/.local/bin:${PATH}"
# コンテナ内では copy モードが安全(bind mount のハードリンク警告回避)
ENV UV_LINK_MODE=copy

USER vscode
