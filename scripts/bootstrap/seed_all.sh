#!/bin/sh
set -e

# Run all bootstrap seeders explicitly instead of as part of app startup.

echo "[Seed] Seeding Standard Roles..."
/app/.venv/bin/python -m app.cli.seed_admin --roles-only

# Only seed the admin user if credentials are provided.
if [ -n "$ADMIN_EMAIL" ] && [ -n "$ADMIN_PASSWORD" ]; then
    echo "[Seed] Seeding Admin User..."
    /app/.venv/bin/python -m app.cli.seed_admin
else
    echo "[Seed] Skipping Admin Seed (ADMIN_EMAIL or ADMIN_PASSWORD not set)"
fi

echo "[Seed] Seeding Job Templates..."
/app/.venv/bin/python -m scripts.bootstrap.seed_jobs

echo "[Seed] Seeding System Tools..."
/app/.venv/bin/python -m scripts.bootstrap.seed_system_tools

echo "[Seed] Seeding Dependency Registry..."
/app/.venv/bin/python -m scripts.bootstrap.seed_dependencies

echo "[Seed] Seeding System Configs..."
/app/.venv/bin/python -m scripts.bootstrap.seed_system_configs
