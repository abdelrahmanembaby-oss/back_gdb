# GriidAi Backend Architecture

This document describes the backend architecture based on the current codebase. It is a system design reference for engineering, operations, and troubleshooting.

## Scope

- API endpoints, agent runtime, tools, workers, storage, and data model.
- Runtime flows (chat, streaming, tasks, files, visualizations).
- Database schema details live in `docs/DB_SCHEMA.md`.

## Non-Goals

- Frontend architecture or UI details.
- Infra-as-code or cluster topology beyond current Compose setup.

## System Context

```mermaid
flowchart LR
  User[User / Client\nBrowser or client app]
  UI[Web UI\nSession + chat UI]
  API[FastAPI Backend\nAuth, sessions, files, tasks]
  Agent[LangGraph Agent Runtime\nLLM + tools]
  Tools[Tool Registry + Tools]
  LLM[LLM Providers\nOpenAI/Google]
  Redis[(Redis\nBroker + Pub/Sub)]
  PG[(Postgres\nUsers, sessions, tasks, tools)]
  FS[(Workspace Files\nLocal Cache / Volume)]
  GCS[(Cloud Storage\nAssets, uploads)]
  Celery[Celery Workers\nLight + heavy]
  CR[Cloud Run Jobs\nHeavy GIS compute]
  Batch[GCP Batch VMs\nExtreme GIS]
  TileSrv[Tile Servers\nRaster/Vector]

  User --> UI
  UI --> API
  UI --> TileSrv
  API --> Agent
  Agent --> Tools
  API --> LLM
  API --> Redis
  API --> PG
  API --> FS
  API --> GCS
  API --> CR
  API --> Batch
  Redis --> Celery
  Celery --> PG
  Celery --> FS
  Celery --> Redis
  CR --> API
  CR --> GCS
  Batch --> API
  Batch --> GCS
```

## Architecture Principles

- Separate asset metadata from physical files.
- Keep storage paths deterministic (`{session_id}/{asset_id}.{ext}`) for lookup stability.
- Treat raster/vector tiling as external services; API only issues short-lived tokens.
- Prefer async execution for heavy GIS work.
- Keep runtime state in Postgres/Redis/GCS, not in memory.

## Execution Mental Model

- API is the control plane: it owns auth, sessions, tasks, persistence, dispatch, and result registration.
- The worker image is a versioned execution runtime, not a dumb shell.
- Dynamic tools are user-authored reusable logic that run on top of that runtime.
- Codebase GIS/internal tools are platform-owned primitives and execution building blocks.

Implication:

- Changes to `app/core/execution/*`, `app/sdk/*`, internal GIS tools, storage/publish behavior, or native runtime dependencies generally require a worker image rollout.
- This is normal versioned-runtime deployment behavior for the current architecture.

## Core Flows

### Chat + Tool Execution

- Client sends chat to `/api/v1/agent`.
- Agent selects tools; tool calls run inline in the current worker.
- Background tasks emit progress and results via SSE and DB updates.

### Tasks and Executors

- Celery is used in development and for light async work.
- Cloud Run jobs handle heavy GIS tasks.
- GCP Batch is reserved for extreme workloads requiring large memory/SSD.
- Task dispatch uses a four-stage pipeline: resolve → orchestrate → persist → execute.

### Storage

- All user files live in GCS.
- Resumable uploads use direct-to-GCS sessions.
- `AssetFile` rows are the source of truth for physical files.
- `Asset` rows describe datasets and lineage.

### Raster Metadata

- Raster assets store physical metadata in `raster_facts`, `visuals`, and COG file metadata.
- Visualization routes generate TiTiler params on the fly from those physical metadata blocks.
- All raster and vector operations now resolve to physical files; `storage.get_path()` no longer materializes virtual views.

## Key Subsystems

### API Server (FastAPI)

Entry point: `app/main.py`.

- Auth, sessions, uploads, tasks, files, visualizations.
- SSE streaming for task and agent updates.
- Rate limiting via SlowAPI + Redis.

### Tool Registry

- Codebase tools live under `app/core/agents/tools/internal/` and are registered with `@internal_tool`.
- Dynamic tools are stored in the `Tool` table and loaded at runtime.
- Dynamic tools should primarily depend on `app/sdk/*` as their public execution surface.
- Deep imports into `app/core/*` should be treated as private platform internals unless explicitly blessed.

### Task Execution

- Worker entrypoint: `app/core/execution/runner.py`.
- Task state is tracked in Postgres and cached in Redis.
- Progress is monotonic and sliced across tool/auto-viz/finalize stages.
- Cloud Run and Batch are executor backends for the same runtime contract; they do not change the control-plane vs runtime split.

### GIS Stack

- Vector preprocessing lives in `app/services/gis/vector/`.
- Raster preprocessing lives in `app/services/gis/raster/`.
- DuckDB is used for SQL-based vector analytics.

## Operational Notes

- Tokens for tile servers are short-lived and scoped to asset path + tile type.
- Upload admission is quota-aware at `/uploads/init` and `/files/storage/usage`.
- Session deletion marks rows deleted and defers storage purge to background cleanup.
