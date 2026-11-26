#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ -f .env ]]; then
    exec uv run --locked --no-sync --env-file .env python -B -X utf8 -m scripts.probe_deepseek "$@"
fi
exec uv run --locked --no-sync python -B -X utf8 -m scripts.probe_deepseek "$@"
