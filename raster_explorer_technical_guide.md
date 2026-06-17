# Technical Guide: Raster Explorer & Imagery Ingestion Pipeline

This document provides a comprehensive technical breakdown of the "Raster Explorer" feature and the end-to-end imagery ingestion pipeline from AWS to Google Cloud Storage (GCS) within the GriidAi project.

---

## 1. Architecture Overview
The ingestion pipeline follows a distributed architecture:
1.  **Client (Frontend)**: STAC-based imagery discovery and selection.
2.  **API Layer (FastAPI)**: Request validation and task orchestration.
3.  **Task Layer (Celery)**: Asynchronous "Cloud-to-Cloud" transfer and processing.
4.  **Storage Layer (GCS)**: Final destination for Cloud-Optimized GeoTIFFs (COGs).
5.  **Index Layer (DuckDB/PostGIS)**: Spatial indexing of the ingested assets.

---

## 2. Frontend Deep-Dive

### Key Files:
*   `src/pages/EarthExplorer.tsx`: The primary UI for searching and selecting satellite scenes.
*   `src/services/imageryIngestApi.ts`: API wrapper for communicating with the backend.

### Critical Functions:
*   **Search Logic:** Uses the STAC API to fetch metadata. Key function: `fetchImagery()` (in EarthExplorer).
*   **Ingestion Trigger:** `handleIngest()` / `ingestImagery()`
    - Sends `productId`, `nodePath` (S3 Key), `dataset`, and `bands` to the backend.
*   **Progress Tracking:** `pollIngestStatus()`
    - Implements a 2-second interval polling mechanism to fetch progress from `/imagery/ingest/status/{asset_id}`.

---

## 3. Backend Deep-Dive

### A. API Orchestration
**File:** `app/api/v1/imagery.py`

*   **`ingest_imagery(request)`**:
    - Validates the user session.
    - Creates a "Pending" `Asset` in the PostgreSQL database.
    - Dispatches the `ingest_imagery_task` to Celery workers.
*   **`get_ingest_status(asset_id)`**:
    - Reads real-time progress stored in the Asset's metadata field (updated by the Celery task).

### B. The Ingestion Engine (Celery Task)
**File:** `app/core/celery/tasks/imagery_ingest.py`

*   **`ingest_imagery_task(...)`**:
    - The entry point for the background process. It wraps the asynchronous logic using `run_async(_run())`.
*   **`_run()` (Inner Function)**: The core pipeline logic:
    1.  **Source Identification:** Determines if the target is **Sentinel-2** (`sentinel-cogs` bucket) or **Landsat** (`usgs-landsat` bucket).
    2.  **Download (`s3.download_file`)**: Downloads the raw file from AWS S3 to a local temporary path (`/tmp/`).
    3.  **COG Validation (`cog_validate`)**: Uses `rio-cogeo` to check if the source is already Cloud-Optimized.
        - *Optimization:* If `is_cog` is True, it skips translation to save CPU time and cost.
    4.  **Translation (`cog_translate`)**: If the file is not a COG, it converts it using the `deflate` profile with `GDAL_NUM_THREADS="ALL_CPUS"`.
    5.  **Upload (`upload_from_filename`)**: Streams the file to GCS. It includes an `_upload_to_gcs_with_retries` helper to handle transient network issues (5 attempts).
    6.  **Registration**: Commits the final file details to the `AssetFile` table.
*   **`_update_status(msg)`**: A helper function that updates the database and publishes real-time progress messages to the Frontend via Redis.

---

## 4. Cloud Infrastructure & Security

### Data Sources (AWS Buckets):
*   **Sentinel-2:** `sentinel-cogs` (Public/Requester Pays fallback).
*   **Landsat:** `usgs-landsat` (Requires **Requester Pays** configuration via AWS credentials).

### Destination (Google Cloud Storage):
*   **Bucket:** Configured via `settings.storage.gcs_bucket` (Default: `assetrx-slr`).
*   **Auth:** Handled via `app/utils/gcs_auth.py` using a Service Account JSON key.

---

## 5. Technology Stack & Libraries

| Library | Purpose |
| :--- | :--- |
| `boto3` | AWS S3 client for downloading imagery. |
| `google-cloud-storage` | Python SDK for uploading files to GCS. |
| `rio-cogeo` | Specialized library for Cloud-Optimized GeoTIFF validation and creation. |
| `celery` | Distributed task queue for long-running background processes. |
| `asyncio` | Used for non-blocking I/O operations within the task. |
| `uvicorn` | ASGI server for the FastAPI application. |

---

## 6. Troubleshooting & Common Issues

*   **FileExistsError (`/app/workspace`):** Usually caused by a broken Docker volume mount. Solution: Restart Docker Desktop and containers.
*   **S3 403 Forbidden:** Occurs if the AWS credentials are missing or if the "Requester Pays" flag is not properly set for USGS data.
*   **GCS Timeout:** Large files (>500MB) may timeout on slow connections. The system uses chunked uploads (8MB chunks) to mitigate this.

---

## 7. Future Maintenance
*   **Adding Sensors:** Modify `ingest_imagery_task` logic to support new S3 buckets or providers (e.g., Copernicus Data Space).
*   **Scaling:** Adjust `UVICORN_WORKERS` and Celery concurrency (`--concurrency`) in `docker-compose.dev.yml` based on server CPU/RAM.
