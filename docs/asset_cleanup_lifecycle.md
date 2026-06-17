# Asset Cleanup Lifecycle

This document defines the cleanup policy for uploaded assets, uploads, tasks, map configs, exports, and session teardown.

## Policy

- `Upload` rows are transient transport state and are always hard-deleted.
- User-uploaded `Asset` and `AssetFile` rows are soft-deleted for auditability.
- `MapConfig` (thematic map) rows are soft-deleted when their backing asset or session is deleted.
- `Export` rows are marked `expired` when their backing asset or session is deleted; TTL expiry also purges them hourly.
- Physical storage (GCS) is deleted asynchronously after DB cleanup commits.
- Task rows are retained. Running tasks are revoked and marked `CANCELLED`, but not deleted.
- `ACTION_REQUIRED` remains the only exception path that preserves the asset for user correction.
- Post-upload ingest is a separate lifecycle stage: `PENDING_INGEST` -> `SCOUTING` -> `PROCESSING|READY|ACTION_REQUIRED|FAILED`.

## Central Owner

Cleanup policy is owned by:

- [cleanup.py](/home/kishor/projects/GriidAi-Backend/app/services/assets/cleanup.py)

This service is the single owner for:

- asset delete (including MapConfig and Export cascade)
- fatal ingest failure cleanup
- session asset cleanup
- fallback cleanup reconciliation

## Entry Points

These paths call the centralized cleanup service instead of implementing their own delete logic:

- user file delete: [files.py](/home/kishor/projects/GriidAi-Backend/app/api/v1/files.py)
- upload cancel for whole asset: [upload_service.py](/home/kishor/projects/GriidAi-Backend/app/services/upload_service.py)
- fatal preprocess failure: [service.py](/home/kishor/projects/GriidAi-Backend/app/services/tasks/service.py)
- fatal ingest verification failure: [assets.py](/home/kishor/projects/GriidAi-Backend/app/core/celery/tasks/assets.py)
- fatal scout failure: [service.py](/home/kishor/projects/GriidAi-Backend/app/services/tasks/service.py)
- stalled ingest state cleanup (`PENDING_INGEST` / `SCOUTING`): [service.py](/home/kishor/projects/GriidAi-Backend/app/services/tasks/service.py)
- ghost scout retry exhaustion: [assets.py](/home/kishor/projects/GriidAi-Backend/app/core/celery/tasks/assets.py)
- session cleanup: [maintenance.py](/home/kishor/projects/GriidAi-Backend/app/core/celery/tasks/maintenance.py)
- zombie stale-upload / orphan-processing cleanup: [service.py](/home/kishor/projects/GriidAi-Backend/app/services/tasks/service.py)
- export TTL expiry: [exports.py](/home/kishor/projects/GriidAi-Backend/app/core/celery/tasks/exports.py)
- export lifecycle (asset/session cascade): [service.py](/home/kishor/projects/GriidAi-Backend/app/services/exports/service.py)

## Decisions By Scenario

### User cancels upload

- Upload cancel is asset-scoped. Cancelling any in-flight upload member cancels the entire asset.
- Result:
  - revoke active preprocess work
  - hard-delete `Upload` rows
  - soft-delete asset rows and asset-file rows
  - soft-delete `MapConfig` rows for affected assets
  - expire `Export` rows for affected assets (GCS files deleted if READY)
  - enqueue storage cleanup

### User deletes file

- Delete the asset and any related derived assets in the same cleanup scope.
- Result:
  - revoke active preprocess work
  - hard-delete `Upload` rows for all assets in scope
  - soft-delete all asset rows and asset-file rows in scope
  - soft-delete all `MapConfig` rows for affected assets (same DB transaction)
  - expire all `Export` rows for affected assets (GCS files deleted if READY; in-flight exports fail naturally via task error)
  - enqueue storage cleanup

### Fatal preprocess failure

- Wrong user-assigned CRS is not cleaned up. It returns to `ACTION_REQUIRED`.
- All other preprocess failures use centralized ingest-failure cleanup.

### Fatal scout failure

- Fatal scout failures use centralized ingest-failure cleanup.
- Ghost scout exhaustion also routes into the same cleanup path.

### Ingest verification failure

- Upload completion no longer assumes the GCS object is immediately readable.
- Assets first move to `PENDING_INGEST`, then a ghost verifier checks:
  - object exists via Storage API
  - object is readable via GDAL `/vsigs/`
- Verifier retry exhaustion routes into centralized ingest-failure cleanup.

### Stalled ingest states

- Assets stuck in `PENDING_INGEST` or `SCOUTING` are treated as broken ingest workflows.
- Periodic cleanup marks them failed through the same centralized ingest-failure path.

### User deletes session

- Active session tasks are cancelled and revoked first.
- Session row is soft-deleted in the API handler.
- Background `cleanup_session_storage_task` then:
  - cleans all session assets through the centralized cleanup service (including MapConfig + Export cascade per asset)
  - expires all session `Export` rows (GCS already deleted by prefix wipe)
  - soft-deletes all session `MapConfig` rows
  - deletes checkpoints
  - deletes local session folder
  - deletes GCS session prefix (`sessions/{session_id}/`)

## Export Lifecycle

Exports are ephemeral format-converted outputs with a 7-day TTL (configurable via `EXPORT_TTL_HOURS`, default 168h).

Four expiry paths:

| Path | Trigger | Result | GCS cleanup |
|------|---------|--------|-------------|
| `expire_asset_exports(db, asset_ids)` | Asset deleted (called from `_soft_delete_assets`) | `EXPIRED` | Yes, if status=READY |
| `expire_session_exports(db, session_id)` | Session deleted (called from `cleanup_session_storage_task`) | `EXPIRED` | No — GCS prefix already wiped |
| `expire_stale_exports(db)` | Celery Beat, hourly (via `expire_stale_exports_task`) | `EXPIRED` | Yes, for any READY export past `expires_at` |
| `fail_stale_pending_exports(db)` | Celery Beat, hourly (via `expire_stale_exports_task`) | `FAILED` | No — no file was ever written |

`fail_stale_pending_exports` covers exports stuck in `PENDING` or `PROCESSING` for longer than `EXPORT_STALE_PENDING_HOURS` (default 24 hours). These are exports whose Celery task never completed due to a worker crash or task hang. They are marked `FAILED` rather than `EXPIRED` since they never produced a downloadable file.

`expire_orphaned_exports` only sweeps `READY` exports from deleted sessions — it does not cover `PENDING`/`PROCESSING` exports from deleted sessions. This is intentional: those are caught by `fail_stale_pending_exports` within 24 hours, which is an acceptable window.

In-flight (PENDING/PROCESSING) exports when an asset is deleted:
- Marked EXPIRED immediately (no GCS cleanup — `storage_path` is NULL at that point)
- The running task fails when it calls `resolve_asset()` → `mark_failed` is a no-op (status already EXPIRED)

## MapConfig (Thematic Maps) Lifecycle

`MapConfig` rows use `SoftDeleteMixin` and have FK references with `ondelete="CASCADE"` on both `asset_id` and `session_id`. However, since all asset and session deletions are **soft-deletes** (not hard DELETEs), the Postgres CASCADE does not fire. Cleanup is handled explicitly at the application level:

| Path | Trigger | Method |
|------|---------|--------|
| Asset deleted | `_soft_delete_assets()` | `UPDATE map_configs SET deleted_at=now WHERE asset_id IN (...)` — same transaction as asset soft-delete |
| Session deleted | `cleanup_session_storage_task` | Separate async call after GCS cleanup |

## Fallback Reconciliation

Five safety nets for eventually consistent cleanup:

- **Zombie task cleanup**: heartbeat-based task recovery for hung processing.
- **Orphaned asset reap**: periodic sweep for `ACTIVE` assets belonging to `SOFT-DELETED` sessions.
- **Stale upload purge**: periodic sweep for assets stuck in `UPLOADING` for > 2 hours.
- **Stalled ingest cleanup**: periodic sweep for assets stuck in `PENDING_INGEST` or `SCOUTING`.
- **Asset residue reconciliation**: periodic sweep for `DELETED` assets with retryable cleanup work.

Celery beat tasks:

- `reconcile_asset_cleanup_state` (Triggered via `reconcile_deleted_asset_residue`)
- `cleanup_zombie_tasks` (Handles zombies and stale uploads)
- `expire_stale_exports` (Hourly TTL-based export expiry)

## Intentional Limits

- Task rows are retained indefinitely.
- The reconciliation task walks deleted assets from DB rows only; no full storage inventory scans.
- `TaskReaper` still exists for generic non-upload task-tree cleanup, but uploaded asset lifecycle is owned by `AssetCleanupService`.
- MapConfig and Export reconciliation on orphaned records is not currently implemented — the application-level cascade handles the common cases.

## Planned Integrity Reconcilers (Post-MVP)

1. **Discovery Reconciliation (Ghost Bytes)**: Worker crashes after GCS upload but before DB commit → lingering GCS objects. Fix: periodic bucket sweep for objects without a corresponding `AssetFile` record.

2. **Lineage Reconciliation (Broken Derived Assets)**: Parent asset deleted, derived asset still references it. Fix: mark dependents `ACTION_REQUIRED`.

3. **Success Reconciliation (Zombie Results)**: Task marked SUCCESS but no output Asset record created. Fix: post-success audit per task type.

## Mental Model

- `TaskReaper`: task-tree blast-radius cleanup for non-upload workflows.
- `AssetCleanupService`: cleanup policy for uploaded asset lifecycle (owns Asset, AssetFile, Upload, MapConfig, Export cascade).
- `ExportService`: export-specific expiry logic (`expire_asset_exports`, `expire_session_exports`, `expire_stale_exports`, `fail_stale_pending_exports`).
- `TaskService`: task state finalization and delegation to cleanup policy.
- Celery maintenance tasks: background execution and eventual consistency.
- Ghost ingest tasks: short-lived verification/scout orchestration, with centralized cleanup on retry exhaustion.
