#!/usr/bin/env bash
set -euo pipefail

pkill -9 -f "celery -A app.core.celery.celery_app" 2>/dev/null || true

echo "Starting celery-light worker..."
uv run celery -A app.core.celery.celery_app worker -Q light -n celery-light@%h --concurrency=2 --loglevel=info &

echo "Starting celery-beat..."
uv run celery -A app.core.celery.celery_app beat --loglevel=info &

wait
