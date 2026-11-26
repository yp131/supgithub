#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ -f .env ]]; then
    exec uv run --locked --env-file .env python -X utf8 xiaosu_bot.py
fi

exec uv run --locked python -X utf8 xiaosu_bot.py
