#!/usr/bin/env bash
set -euo pipefail

echo "Stopping any existing uvicorn/celery processes..."
pkill -9 -f "uvicorn app.main:app" 2>/dev/null || true
pkill -9 -f "celery -A app.core.celery.celery_app" 2>/dev/null || true

if lsof -i :8000 >/dev/null 2>&1; then
  lsof -t -i :8000 | xargs -r kill -9
fi

echo "Starting uvicorn..."
uv run uvicorn app.main:app --reload --reload-exclude ".venv" &

echo "Starting celery-light worker..."
uv run celery -A app.core.celery.celery_app worker -Q light -n celery-light@%h --concurrency=2 --loglevel=info &

echo "Starting celery-beat..."
uv run celery -A app.core.celery.celery_app beat --loglevel=info &

cleanup() {
  pkill -9 -f "uvicorn app.main:app" 2>/dev/null || true
  pkill -9 -f "celery -A app.core.celery.celery_app" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

echo "All services running. Press Ctrl+C to stop."
wait
