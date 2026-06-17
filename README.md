# GriidAi Backend

Backend service for the GriidAi platform. This repository contains a high-performance FastAPI API, a LangGraph-powered AI analyst, and a hybrid task execution engine (Celery + Cloud Run) optimized for large-scale geospatial data engineering.

## Architecture Highlights

- **Hybrid Compute Engine**: Lightweight maintenance and system tasks run on Celery, while heavy geospatial compute (GDAL, DuckDB) is dispatched to isolated serverless Cloud Run Jobs.
- **Cloud-Agnostic Storage**: A unified storage abstraction supporting both local filesystem (for Development) and Google Cloud Storage (for Production) with GCS Resumable Upload support for large files.
- **AI Analyst**: Built on LangGraph, utilizing a dynamic tool registry that executes AI-generated code in isolated environments.
- **Stateless GIS**: Optimized for "Planetary Scale" data, leveraging DuckDB lazy loading and COG (Cloud Optimized GeoTIFF) streaming.

## Project Structure

- `app/` - Application code
  - `api/` - FastAPI endpoints (Auth, Sessions, Files, Tasks)
  - `core/` - System core (Execution, Logging, Middleware, Dispatchers)
    - `gis/` - Core geospatial task logic (preprocessing, auto-viz, manifest building)
    - `agents/` - LangGraph agent, graph nodes, and tool definitions
  - `sdk/` - Shared SDK for context injection and storage access during task execution
  - `models/` - SQLModel ORM entities
  - `services/` - Business logic (Uploads, Database, Storage Providers)
  - `utils/` - Shared utilities (GIS IO, DuckDB, Sanitization)
- `alembic/` - Database migrations
- `docs/` - Architecture diagrams and design specifications
- `scripts/` - Bootstrap, dev, deploy, and manual utilities

## Requirements

- Python 3.12+
- [uv](https://github.com/astral-sh/uv)
- Postgres (local or Docker)
- Redis (local or Docker)

## Local Development (uv)

Install dependencies:

```bash
uv sync
```

### Start API + Celery

For local development, the backend runs a single `celery-light` worker for the `light` queue plus a separate `celery-beat` scheduler.

Start the full stack (foreground with live logs):

```bash
./scripts/dev/start-dev.sh
```

Stop them:

```bash
pkill -9 -f "uvicorn app.main:app"
pkill -9 -f "celery -A app.core.celery.celery_app"
```

### Database migrations

```bash
alembic upgrade head
```

## Docker Orchestration

The project provides multiple compose profiles for different needs:

- **Lean Stack**: API + `celery-light` + `celery-beat` + Redis + DB
  ```bash
  docker compose -f docker-compose.dev.yml up --build
  ```
- **Full Stack**: Includes Flower (Celery monitoring), Prometheus, and Grafana.
  ```bash
  docker compose up --build
  ```

### Environment Overrides

When running via Docker, service URLs are automatically overridden by the compose network:
- `POSTGRES_URL=postgresql://postgres:admin@db:5432/griidai-dev`
- `REDIS_URL=redis://redis:6379/0`

## Testing

Run the full test suite (API and Unit tests):

```bash
uv run pytest
```

Tests utilize an in-memory SQLite database and mocked Redis/Storage calls, requiring no external infrastructure.
