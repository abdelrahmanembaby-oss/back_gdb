# GriidAi Database Schema

This document describes the current Postgres schema based on the SQLAlchemy models in `app/models/`. It includes table fields, relationships, and JSONB payload shapes used by the application.

## Conventions

- All **external entities** use UUIDv7 primary keys via `BaseModel`.
- All **internal entities** use integer primary keys via `InternalBaseModel`.
- `created_at` and `updated_at` exist on all tables via base mixins.
- `deleted_at` is present on tables that use soft delete (`SoftDeleteMixin`).
- JSONB columns are documented with known keys and shapes used in the codebase.

## ER Diagram

```mermaid
erDiagram
    USER ||--o{ SESSION : has
    USER ||--o{ USER_AUTH_SESSION : has
    USER ||--o{ PASSWORD_RESET_TOKEN : has
    USER ||--o{ USER_ROLE : has
    ROLE ||--o{ USER_ROLE : grants
    USER ||--o{ REFERRAL : referrer
    USER ||--o| REFERRAL : referred
    USER ||--o{ CREDIT_TRANSACTION : has
    USER ||--o{ RESOURCE_USAGE : has
    USER ||--o{ DEPENDENCY_USAGE_LOG : has

    SESSION ||--o{ TASK : has
    SESSION ||--o{ ASSET : has
    SESSION ||--o{ MAP_CONFIG : has
    SESSION ||--o{ DEPENDENCY_USAGE_LOG : has

    ASSET ||--o{ ASSET_FILE : has
    ASSET ||--o{ UPLOAD : has
    ASSET ||--o{ MAP_CONFIG : visualizes
    ASSET ||--o{ ASSET : root_parent_container

    TASK }o--|| JOB : uses

    DEPENDENCY_REGISTRY ||--o{ DEPENDENCY_USAGE_LOG : uses
```

## Core Data Plane Tables

### `user`

Columns:

- `id` UUIDv7 PK
- `email` string, unique
- `hashed_password` string, nullable
- `first_name` string
- `last_name` string, nullable
- `google_id` string, nullable
- `profile_picture` string, nullable
- `is_active` boolean
- `referral_code` string, unique
- `current_credit_balance` numeric(12,4)
- `created_at` timestamp
- `updated_at` timestamp
- `deleted_at` timestamp nullable

### `session`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id`
- `name` string
- `created_at` timestamp
- `updated_at` timestamp
- `deleted_at` timestamp nullable

### `assets`

Columns:

- `id` UUIDv7 PK
- `user_id` UUIDv7
- `session_id` FK -> `session.id`
- `kind` string (`vector` | `raster` | `tabular` | other)
- `root_asset_id` FK -> `assets.id` nullable
- `parent_asset_id` FK -> `assets.id` nullable
- `container_asset_id` FK -> `assets.id` nullable
- `asset_role` string nullable (`standalone` | `container_root` | `layer_child`)
- `name` string
- `status` string (`uploading` | `pending_ingest` | `scouting` | `processing` | `action_required` | `ready` | `failed` | `cancelled`)
- `blocking_issues` JSONB nullable
- `source` string (`user_upload` | `tool_generated`)
- `created_by_task_id` FK -> `task.id` nullable
- `metadata` JSONB nullable
- `created_at` timestamp
- `updated_at` timestamp
- `deleted_at` timestamp nullable

`assets.metadata` JSONB fields:

- Canonical keys validated by `AssetMetadataModel` in `app/services/assets/semantics.py`.
- Lineage fields are stored in columns (`root_asset_id`, `parent_asset_id`, `container_asset_id`, `asset_role`).
- Vector assets are physical.
- `layer_name` string
- `crs` string
- `bounds_wgs84` array[float]
- `geometry_types` array[string]
- `feature_count` int
- `join_field` string
- `schema` object
- `bands` array[object]
- `raster_facts` object
- `visuals` object
- `titiler_params` string **response-only** — generated in `/visualizations` responses; not persisted

Note: geometry column is inferred from `schema` at runtime (not stored as `geom_col`).

Tabular assets typically store only:

- `schema`
- `feature_count`

Notes:

- `pixel_count` is computed transiently from `raster_facts` for execution sizing and is not persisted in `assets.metadata`.
- `layers` / `layer_count` may appear in _discovery/scout_ metadata for multi-layer sources, but the
  canonical processed assets are single-layer (multi-layer vector uploads are rejected).


`raster_facts` shape:

- `crs` string
- `width` int
- `height` int
- `geo_transform` array[float] (6-element GDAL transform: [origin_x, width, rot_x, origin_y, rot_y, height])
- `block_size` array[int] (e.g. [512, 512])
- `bands_count` int
- `dtype` string
- `nodata` any

Note: `bounds_wgs84` is stored at the top level of `assets.metadata`, not inside `raster_facts`.

`visuals` shape:

- `colormap` object (ID -> RGBA array) **optional**

### `asset_files`

Columns:

- `id` UUIDv7 PK
- `asset_id` FK -> `assets.id`
- `file_format` string (`geoparquet` | `cog` | `pmtiles` | `csv` | `shp` | etc.)
- `purpose` string (`data` | `viz` | `original` | `sidecar`)
- `filename` string
- `storage_path` string (GCS key)
- `size_bytes` bigint
- `source` string (`user_upload` | `tool_generated`)
- `created_by_task_id` FK -> `task.id` nullable
- `status` string (`active` | `purged`)
- `metadata` JSONB nullable
- `created_at` timestamp
- `updated_at` timestamp
- `deleted_at` timestamp nullable

`asset_files.metadata` JSONB fields:

- Canonical keys validated by `AssetFileMetadataModel` in `app/services/assets/semantics.py`.
- `source_filename` string
- `layer_count` int
- `layer_name` string
- `minzoom` int
- `maxzoom` int
- `center` array[float]
- `bounds_wgs84` array[float]
- `geometry_types` array[string]
- `bands` array[object]
- `file_facts` object

Note: For rasters, per-band stats and `file_facts` are stored on the COG `asset_files.metadata` (purpose=`data`).

`file_facts` shape for raster files:

- `driver` string
- `crs_native` string
- `description` string

`bands` shape for rasters (MVP slimmed band info):

- `band` int
- `type` string
- `description` string nullable
- `colorInterpretation` string nullable
- `noDataValue` any nullable
- `scale` float nullable
- `offset` float nullable
- `min` float nullable
- `max` float nullable
- `mean` float nullable
- `std` float nullable
- _Note: block size, overviews, and color tables are omitted to reduce DB bloat._

### `uploads`

Columns:

- `id` UUIDv7 PK
- `asset_id` FK -> `assets.id`
- `upload_type` string (`single` | `resumable` | `tool_output`)
- `filename` string
- `file_format` string
- `purpose` string
- `object_name` string nullable
- `upload_url` string nullable
- `file_size` bigint
- `status` string (`uploading` | `completing` | `completed` | `failed` | `cancelled`)
- `created_at` timestamp
- `updated_at` timestamp

Notes:

- Upload rows are **retained** after completion and marked `completed`. They are not deleted on completion.

### `map_configs`

Columns:

- `id` UUIDv7 PK
- `session_id` FK -> `session.id`
- `asset_id` FK -> `assets.id`
- `name` string
- `description` string nullable
- `config` JSONB
- `created_at` timestamp
- `updated_at` timestamp
- `deleted_at` timestamp nullable

`map_configs.config` JSONB fields:

- Map UI settings and layers (no strict schema enforced in code).

## Tasking and Execution Tables

### `task`

Columns:

- `id` UUIDv7 PK
- `external_id` string
- `executor` string (`cloud_run` | `celery` | `batch`)
- `name` string
- `description` string nullable
- `status` string (`PENDING` | `PROGRESS` | `SUCCESS` | `FAILURE` | `CANCELLED`)
- `failure_code` string nullable
- `result` JSONB nullable
- `session_id` FK -> `session.id`
- `details` JSONB nullable
- `progress_message` string nullable
- `progress_percent` float nullable
- `toolcall_id` string nullable
- `tool_type` string
- `parent_id` FK -> `task.id` nullable
- `escalated_from_id` FK -> `task.id` nullable
- `trace_id` string nullable
- `job_id` FK -> `job.id` nullable
- `billable_duration_seconds` float nullable
- `estimated_cost` numeric(10,6) nullable
- `cost_metadata` JSONB nullable
- `performance_metrics` JSONB nullable
- `created_at` timestamp
- `updated_at` timestamp

`task.details` JSONB fields:

- `args` object (tool args)
- `retry_count` int
- `escalated_from_id` UUID nullable

`task.result` JSONB fields (TaskExecutionResult):

- `task_id` UUID
- `external_id` string
- `session_id` UUID
- `status` string
- `name` string
- `message` string
- `payload` object
- `artifacts` object
- `manifest` object
- `toolcall_id` string nullable
- `resources` object nullable
- `io_metrics` object nullable
- `failure_code` string nullable
- `error_details` object nullable

`task.result.artifacts` (map of label -> artifact spec):

- `path` string (local path used by the worker; relative to workspace when possible)
- `gcs_path` string nullable
- `filename` string nullable
- `size` int nullable
- `uploaded` boolean nullable
- `purpose` string (e.g. `data`, `viz`, `sidecar`)
- `file_format` string (e.g. `geoparquet`, `cog`, `pmtiles`)
- `name` string nullable (asset display name)
- `asset_id` string nullable
- `asset_metadata` object nullable
- `metadata` object nullable (file-level metadata)

`task.cost_metadata` JSONB fields:

- `tier` string
- `cpu_rate` float
- `mem_rate_gb` float
- `ssd_rate_gb` float
- `allocated_cpu` float
- `allocated_mem_mib` int
- `ssd_count` int
- `base_fee` float

`task.performance_metrics` JSONB fields:

- `cpu_min` float
- `cpu_max` float
- `cpu_avg` float
- `mem_min_mib` float
- `mem_max_mib` float
- `mem_avg_mib` float
- `bytes_processed` float nullable
- `files_processed` float nullable

### `job`

Columns:

- `id` int PK
- `name` string
- `executor` string
- `identifier` string
- `cpu` float
- `memory_mib` int
- `cpu_price_per_sec` float
- `memory_price_per_sec` float
- `ssd_price_per_gb_sec` float
- `base_fee` float
- `ssd_count` int
- `config` JSONB nullable
- `is_active` boolean
- `created_at` timestamp
- `updated_at` timestamp

`job.config` JSONB fields:

- Provider-specific fields (e.g., `timeout`, `machine_type`, `provisioning_model`).

## Identity, Auth, and Governance Tables

### `user_auth_session`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id`
- `details` JSONB
- `is_revoked` boolean
- `last_active_at` timestamp
- `expires_at` timestamp
- `created_at` timestamp
- `updated_at` timestamp

`user_auth_session.details` JSONB fields:

- `ip` string
- `user_agent` string
- `location` object
- `device_name` string

### `password_reset_token`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id`
- `token_hash` string
- `expires_at` timestamp
- `used_at` timestamp nullable
- `created_at` timestamp
- `updated_at` timestamp

### `role`

Columns:

- `id` int PK
- `name` string
- `created_at` timestamp
- `updated_at` timestamp

### `user_role`

Columns:

- `user_id` FK -> `user.id`
- `role_id` FK -> `role.id`

### `referral`

Columns:

- `id` UUIDv7 PK
- `referrer_id` FK -> `user.id`
- `referred_id` FK -> `user.id`
- `status` string
- `reward_granted` boolean
- `reward_type` string nullable
- `signup_ip` string nullable
- `device_fingerprint` string nullable
- `qualified_at` timestamp nullable
- `created_at` timestamp
- `updated_at` timestamp

### `credit_transaction`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id`
- `amount` numeric(12,4)
- `type` string
- `details` JSONB nullable
- `expires_at` timestamp nullable
- `expiry_processed` boolean
- `created_at` timestamp
- `updated_at` timestamp

`credit_transaction.details` JSONB fields:

- `task_id` UUID nullable
- `referral_id` UUID nullable
- `reason` string nullable

### `resource_usage`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id`
- `session_id` FK -> `session.id` nullable
- `resource_type` string
- `quantity` int
- `usage_date` date
- `metadata` JSONB nullable
- `created_at` timestamp
- `updated_at` timestamp

`resource_usage.metadata` JSONB fields:

- `basemap_id` string nullable
- `tile_type` string nullable
- `asset_id` UUID nullable

### `system_configs`

Columns:

- `id` int PK
- `key` string
- `value` JSON/JSONB
- `category` string
- `description` string nullable
- `created_at` timestamp
- `updated_at` timestamp

### `dependency_registry`

Columns:

- `id` int PK
- `name` string, unique
- `category` string
- `status` string
- `license` string nullable
- `citation` string nullable
- `rejection_reason` string nullable
- `usage_count` int
- `first_seen_at` timestamp
- `last_reported_at` timestamp
- `version_hint` string nullable
- `created_at` timestamp
- `updated_at` timestamp

### `dependency_usage_log`

Columns:

- `id` int PK
- `dependency_id` FK -> `dependency_registry.id`
- `dependency_name_snapshot` string
- `action` string
- `purpose` text nullable
- `prompt_excerpt` text nullable
- `version_hint` string nullable
- `blocked_reason` string nullable
- `user_id` FK -> `user.id` nullable
- `session_id` FK -> `session.id` nullable
- `created_at` timestamp
- `updated_at` timestamp

### `tool`

Columns:

- `id` UUIDv7 PK
- `name` string
- `display_name` string
- `type` string (`tool` | `workflow`)
- `description` string
- `is_background` boolean
- `code` string nullable
- `function_name` string nullable
- `status` string (`pending` | `approved` | `rejected`)
- `is_active` boolean
- `visibility` string (`user` | `system`)
- `source` string (`codebase` | `database`)
- `deleted_at` timestamp nullable
- `created_at` timestamp
- `updated_at` timestamp

### `python_code`

Columns:

- `id` UUIDv7 PK
- `code` string
- `description` string nullable
- `toolcall_id` string nullable
- `type` string (`tool` | `workflow`)
- `created_at` timestamp
- `updated_at` timestamp

### `feedback`

Columns:

- `id` UUIDv7 PK
- `user_id` FK -> `user.id` nullable
- `user_name` string
- `user_email` string
- `rating` int
- `feedback_type` string
- `message` text
- `stay_in_touch` boolean
- `status` string
- `sentiment_bucket` string nullable
- `created_at` timestamp
- `updated_at` timestamp
