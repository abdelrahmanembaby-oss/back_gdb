#!/usr/bin/env bash
set -euo pipefail

pkill -9 -f "uvicorn app.main:app" 2>/dev/null || true

if lsof -i :8000 >/dev/null 2>&1; then
  lsof -t -i :8000 | xargs -r kill -9
fi

exec uv run uvicorn app.main:app --reload
