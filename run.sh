#!/usr/bin/env bash
# GitHub 热榜日报 -> 飞书。cron 在太平洋时间 16:00 / 17:00 各触发一次，
# 仅当北京时间为 08 点时才真正执行，以兼容夏令时。
#   ./run.sh --force            立即运行并推送
#   ./run.sh --force --dry-run  只预览卡片，不推送
cd "$(dirname "$0")" || exit 1
export PATH="/usr/local/bin:$PATH"  # cron 的 PATH 不含 gh 所在目录
if [ "$1" = "--force" ]; then
  shift
elif [ "$(TZ=Asia/Shanghai date +%H)" != "08" ]; then
  exit 0
fi
set -a; . ./.env; set +a
# GitHub API 读取用 token（免认证每小时只有 60 次）；只发往 api.github.com
GITHUB_TOKEN="${GITHUB_TOKEN:-$(gh auth token 2>/dev/null)}"; export GITHUB_TOKEN
mkdir -p logs
exec .venv/bin/python digest.py "$@" >> logs/bot.log 2>&1
