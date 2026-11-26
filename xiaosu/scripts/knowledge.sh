#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ -f .env ]]; then
    exec uv run --locked --env-file .env python -B -X utf8 -m app.knowledge_cli "$@"
fi
exec uv run --locked python -B -X utf8 -m app.knowledge_cli "$@"
