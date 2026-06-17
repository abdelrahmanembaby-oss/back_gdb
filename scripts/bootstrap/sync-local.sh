#!/usr/bin/env bash
set -euo pipefail

# Industrial Local Sync Script
# Runs all migrations and seeders locally using 'uv'

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

echo "🚀 Starting Local Environment Sync..."

# 0. Check for .env
if [ ! -f ".env" ]; then
    echo "⚠️  No .env file found. Copying .env.example..."
    cp .env.example .env
fi

# 1. Migrate Schema
echo "📦 Running Database Migrations..."
uv run alembic upgrade head

# 2. Seed Standard Roles & Default Local Admin
echo "🔑 Seeding Standard Roles & Local Admin..."
ADMIN_EMAIL=admin@griidai.com ADMIN_PASSWORD=Password123! ADMIN_FIRST_NAME=Admin uv run python -m app.cli.seed_admin

# 3. Seed Job Templates (For Cost Tracking)
echo "⚙️  Seeding Job Templates..."
uv run python -m scripts.bootstrap.seed_jobs

# 4. Seed System Tools
echo "🛠️  Seeding System Tools..."
uv run python -m scripts.bootstrap.seed_system_tools

# 5. Seed Dependency Registry
echo "📚 Seeding Dependency Registry..."
uv run python -m scripts.bootstrap.seed_dependencies

# 6. Seed System Configs
echo "🌐 Seeding System Configs..."
uv run python -m scripts.bootstrap.seed_system_configs

echo -e "\n✨ Local sync complete! Your environment is up to date."
