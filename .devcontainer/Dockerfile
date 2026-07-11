# syntax=docker/dockerfile:1

# Microsoft の devcontainer 標準ベース。非root ユーザ(vscode)、git、curl、sudo 等を同梱。
# arm64(Apple Silicon)/ amd64 両対応のマルチアーキイメージです。
FROM mcr.microsoft.com/devcontainers/base:debian-12

# marimo-pair が必要とする jq を追加(bash / curl はベースに同梱済み)
RUN apt-get update \
    && apt-get install -y --no-install-recommends jq \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# uv を公式イメージからコピー(uv 自身がバイナリ1個で完結)。
# 再現性のためバージョンをピン留め。更新時はタグを上げて動作確認する。
COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /uvx /bin/

# uv 管理 Python / プロジェクト venv / Claude Code / uv tool はここに入る
ENV PATH="/home/vscode/.local/bin:${PATH}"
# コンテナ内では copy モードが安全(bind mount のハードリンク警告回避)
ENV UV_LINK_MODE=copy

USER vscode
