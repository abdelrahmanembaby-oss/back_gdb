# Cloud Run Worker Deployment Steps

This document describes the current worker deployment model with the MVP tier catalog.

## Current Setup Snapshot (What Exists Today)

- Build pipeline for worker image:
  - `scripts/deploy/build-runner.sh` -> submits `cloudbuild.yaml`.
  - `cloudbuild.yaml` builds `Dockerfile.cloudrun` and pushes:
    - `${_IMAGE_PATH}:builder-cache`
    - `${_IMAGE_PATH}:${_ENV}`
    - `${_IMAGE_PATH}:${SHORT_SHA}`
    - `${_IMAGE_PATH}:latest`
- Cloud Run worker job deployment:
  - `scripts/deploy/deploy-tiers.sh` deploys one Cloud Run Job per tier in parallel.
  - Job naming convention: `griidai-job-<environment>-<tier-slug>`.
- Runtime execution entrypoint:
  - `Dockerfile.cloudrun` sets `ENTRYPOINT ["python3", "scripts/deploy/cloud_run_runner.py"]`.
  - `cloud_run_runner.py` reads `TASK_PAYLOAD_JSON` and executes tool logic through the unified execution path.
- DB tier registration:
  - `scripts/bootstrap/seed_jobs.py` upserts the active Cloud Run + Batch tiers.
  - Legacy tiers are deactivated (not hard-deleted) to preserve historical links.
- App startup seeding:
  - `scripts/bootstrap/entrypoint.sh` runs migrations + seeders (including `seed_jobs`) before server start.

## 1. Build Phase
The worker code must be containerized into the `griidai-runner` image.

- **Script**: `scripts/deploy/build-runner.sh`
- **Action**: Submits the project root to Google Cloud Build using `cloudbuild.yaml`.
- **Result**: A tagged image at `us-east1-docker.pkg.dev/assetrx-slr/griidai-docker/griidai-runner:[SHA]`.

## 2. Deployment Phase
Each Cloud Run tier is deployed as a unique Cloud Run Job.

- **Script**: `scripts/deploy/deploy-tiers.sh`
- **Execution**: `./scripts/deploy/deploy-tiers.sh [environment] [image_sha]`
- **Mechanism**: Performs parallel `gcloud run jobs deploy` for:
  - `cloudrun-xs` (1 vCPU, 2 Gi)
  - `cloudrun-s` (2 vCPU, 4 Gi)
  - `cloudrun-m` (4 vCPU, 8 Gi)
  - `cloudrun-l` (4 vCPU, 16 Gi)
  - `cloudrun-xl` (6 vCPU, 24 Gi)
  - `cloudrun-xxl` (8 vCPU, 32 Gi)
- **Key Settings**:
  - Timeout: `14400s`
  - Retries: `0`
  - Entrypoint: `python scripts/deploy/cloud_run_runner.py` (defined in `Dockerfile.cloudrun`)
  - Runtime env injection: `GRIIDAI_COMPUTE_CPU`, `GRIIDAI_COMPUTE_MEM_MIB`, and GCS HMAC keys

## 3. Database Registration
The API server requires active job tiers in DB for dispatching.

- **Script**: `scripts/bootstrap/seed_jobs.py`
- **Action**: Upserts current Cloud Run + Batch tiers in `Job` and deactivates legacy tiers.
- **Note**: Called automatically by `scripts/bootstrap/entrypoint.sh` on container startup.

## 4. Current Tier Catalog
Cloud Run:
- `cloudrun_xs`: 1 vCPU / 2 GB
- `cloudrun_s`: 2 vCPU / 4 GB
- `cloudrun_m`: 4 vCPU / 8 GB
- `cloudrun_l`: 4 vCPU / 16 GB
- `cloudrun_xl`: 6 vCPU / 24 GB
- `cloudrun_xxl`: 8 vCPU / 32 GB

Batch:
- `batch_s`: 4 vCPU / 16 GB
- `batch_m`: 8 vCPU / 32 GB
- `batch_l`: 16 vCPU / 64 GB (hard cap)

## 5. Current Orchestrator Alignment
- Tier selection defaults/fallbacks are aligned to the current catalog:
  - Cloud Run default fallback tier: `cloudrun_m`
  - Cloud Run max RAM routing threshold: `32 GB`
  - Batch hard cap: `64 GB`
- OOM escalation behavior:
  - Cloud Run escalates within Cloud Run first.
  - If Cloud Run is exhausted, escalation can hand off to Batch at equal-or-higher RAM class.
  - Batch escalates only within Batch tiers.

## 6. Image Management
- **Script**: `scripts/deploy/manage-images.sh`
- **Action**: Utility to `list`, `prune`, or `delete` specific runner images from Artifact Registry.

## 7. Operational Commands (Current)

1. Build worker image:
```bash
./scripts/deploy/build-runner.sh
```

2. Deploy Cloud Run worker tiers:
```bash
./scripts/deploy/deploy-tiers.sh development <image_sha>
```

3. Seed/update tier records in DB:
```bash
uv run python -m scripts.bootstrap.seed_jobs
```

4. Optional image cleanup:
```bash
./scripts/deploy/manage-images.sh list
./scripts/deploy/manage-images.sh prune 10
```

## 8. Explicit Scope of This Surface

- This document reflects the current deployment surface used for worker image build, tier job deployment, and tier registration.
