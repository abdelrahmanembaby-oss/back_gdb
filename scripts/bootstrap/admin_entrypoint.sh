#!/bin/sh
set -e

PYTHON=$(which python3)

echo "[Admin] Checking DB connection..."
$PYTHON -c "
import os, psycopg
url = os.environ.get('POSTGRES_URL', '')
if not url:
    print('[Admin] POSTGRES_URL not set')
    raise SystemExit(1)
try:
    conn = psycopg.connect(url)
    conn.close()
    print('[Admin] DB connection OK')
except Exception as e:
    print(f'[Admin] DB connection FAILED: {e}')
    raise SystemExit(1)
"

echo "[Admin] Running DB migrations..."
cd /tmp
PYTHONPATH="/usr/local/lib/python3.12/dist-packages:/usr/lib/python3/dist-packages:/app:/app/scripts" \
alembic -c /app/alembic.ini upgrade head

echo "[Admin] Seeding standard roles..."
$PYTHON -m app.cli.seed_admin --roles-only

if [ -n "${ADMIN_EMAIL:-}" ] && [ -n "${ADMIN_PASSWORD:-}" ]; then
    echo "[Admin] Seeding admin user..."
    $PYTHON -m app.cli.seed_admin
else
    echo "[Admin] Skipping admin user (ADMIN_EMAIL or ADMIN_PASSWORD not set)"
fi

echo "[Admin] Seeding job templates..."
$PYTHON -m scripts.bootstrap.seed_jobs

echo "[Admin] Seeding system tools..."
$PYTHON -m scripts.bootstrap.seed_system_tools

echo "[Admin] Seeding dependency registry..."
$PYTHON -m scripts.bootstrap.seed_dependencies

echo "[Admin] Seeding system configs..."
$PYTHON -m scripts.bootstrap.seed_system_configs

echo "[Admin] Running LLM usage backfill..."
BACKFILL_ARGS=""

if [ "${BACKFILL_LLM_USAGE_APPLY:-0}" = "1" ]; then
    BACKFILL_ARGS="$BACKFILL_ARGS --apply"
fi

if [ -n "${BACKFILL_LLM_USAGE_BEFORE:-}" ]; then
    BACKFILL_ARGS="$BACKFILL_ARGS --before ${BACKFILL_LLM_USAGE_BEFORE}"
fi

if [ -n "${BACKFILL_LLM_USAGE_LIMIT:-}" ]; then
    BACKFILL_ARGS="$BACKFILL_ARGS --limit ${BACKFILL_LLM_USAGE_LIMIT}"
fi

# shellcheck disable=SC2086
$PYTHON -m scripts.manual.backfill_llm_usage_from_checkpoints $BACKFILL_ARGS

echo "[Admin] Done."
