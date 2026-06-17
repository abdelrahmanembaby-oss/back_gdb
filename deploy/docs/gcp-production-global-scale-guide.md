# GCP Production Global Scale Guide

## Goal

This production profile is tuned for the current non-Kubernetes target:

- 100+ concurrent users
- globally distributed read traffic
- private data plane for stateful services
- Cloud Run + worker pools + managed edge services only

## Production baseline

The `deploy/env/prod/config.env` profile now assumes:

- dedicated production project: `griidai-prod`
- FastAPI on Cloud Run with 2 warm instances
- global HTTPS load balancer in front of the API
- React frontend on Cloud Run with 1 warm origin instance
- Cloud CDN in front of the frontend
- 2 light worker-pool instances
- 2 heavy worker-pool instances
- Cloud SQL Postgres on a safer 2 vCPU / 7.5 GiB baseline
- Memorystore Redis on 4 GiB

## Edge architecture

The production edge layer is intentionally split:

- web: `app.griidai.com`
  - Global HTTPS load balancer
  - Cloud CDN enabled
  - Cloud Run frontend as the origin through a serverless NEG
- api: `api.griidai.com`
  - Global HTTPS load balancer
  - no CDN caching by default
  - Cloud Run FastAPI service as the origin through a serverless NEG

This improves global latency and keeps cacheable frontend traffic away from the origin while leaving API responses correct for dynamic workloads.

## Production rollout order

1. Update `deploy/env/prod/config.env`
2. Update:
   - `deploy/env/prod/app.env`
   - `deploy/env/prod/worker.env`
   - `deploy/env/prod/web.env.production`
   - `deploy/env/prod/secret-values.env`
3. Confirm the project split:
   - `preprod` uses `griidai-pre-prod`
   - `prod` uses `griidai-prod`
4. Bootstrap and sync:

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh prod
bash deploy/scripts/gcp/02_sync_secret_env_files.sh prod
```

5. Build and deploy runtime services:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh prod all
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh prod
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh prod
bash deploy/scripts/gcp/05_deploy_workers.sh prod
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh prod
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh prod
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh prod
```

6. Deploy the global edge:

```bash
bash deploy/scripts/gcp/15_deploy_global_edge.sh prod
```

7. Create or update the public DNS `A` records:
   - `app.griidai.com` -> printed frontend edge IP
   - `api.griidai.com` -> printed API edge IP
8. Wait for Google-managed certificates to become `ACTIVE`
9. Validate:
   - frontend loads globally through `app.griidai.com`
   - API health and login flows work through `api.griidai.com`
   - frontend points to `https://api.griidai.com/api/v1`

## What to scale first

Scale in this order to stay efficient:

1. CDN hit rate
2. API max instances
3. worker-pool instance counts
4. Cloud SQL size
5. Memorystore size
6. per-instance CPU / memory

This order keeps the cheapest horizontal gains ahead of the more expensive stateful upgrades.

## Scale-up levers

### Frontend

Scale when:

- frontend origin logs show bursts even with CDN enabled
- cache hit ratio is lower than expected
- asset or HTML responses spike in latency

First changes:

- raise `WEB_RUN_MAX_INSTANCES`
- improve cache headers in the frontend/Nginx origin
- keep `WEB_RUN_MIN_INSTANCES=1` unless you see repeat cold starts from cache misses

### API

Scale when:

- p95 / p99 request latency rises
- requests queue during regional bursts
- instance CPU is hot or slow endpoints block light endpoints

First changes:

- raise `RUN_MAX_INSTANCES` from `12` to `16` or `24`
- if latency is bursty, lower `RUN_CONCURRENCY` from `8` to `4`
- if instances remain saturated, raise `RUN_CPU` to `4` and `RUN_MEMORY` to `8Gi`

### Workers

Scale when:

- Celery queue depth grows faster than it drains
- heavy jobs wait too long before starting
- worker pools show OOM or CPU saturation

First changes:

- raise `WORKER_POOL_LIGHT_INSTANCES`
- raise `WORKER_POOL_HEAVY_INSTANCES`
- only then increase `WORKER_POOL_HEAVY_MEMORY` and `WORKER_POOL_HEAVY_CPU`

### Cloud SQL

Scale when:

- CPU stays hot
- active connections climb toward limits
- query latency rises even when API scaling helps only partially

First changes:

- move from 2 vCPU to 4 vCPU
- increase storage headroom
- review application connection pooling before jumping tiers

### Redis / Memorystore

Scale when:

- broker memory pressure rises
- Celery result retention grows
- queue usage increases during international peaks

First changes:

- raise `MEMORYSTORE_SIZE_GB`
- reduce result retention if old task results are not needed as long

## Global growth checkpoints

### Up to about 100 concurrent users

Stay with the current `prod` profile.

### A few hundred concurrent users

- raise API `RUN_MAX_INSTANCES`
- keep 2 warm API instances
- raise light worker-pool instances first
- keep frontend behind CDN and tune caching headers before adding origin capacity

### 500+ concurrent users or strong international bursts

- raise API warm instances to 3 or 4
- split API capacity planning by read-heavy vs write-heavy paths
- consider regional traffic steering only after the single-region edge + Cloud Run profile is clearly saturated
- upgrade Cloud SQL and Redis before moving to a more complex control plane

## Minimum production checks after each scaling change

- `09_inventory_environment_resources.sh` reports the expected resources
- API p95 latency improves or remains stable
- worker queue depth returns to normal
- Cloud SQL CPU and connection metrics remain healthy
- Cloud CDN is serving the frontend as expected

## Current observability stance

For the first production rollout:

- keep `OBSERVABILITY_ENABLED=false`
- use Cloud Monitoring and Cloud Logging first
- add a dedicated production Grafana footprint later only when the operational need is proven

For dashboard design guidance that keeps `preprod` and `prod` separate, use:

- `deploy/docs/gcp-grafana-environment-dashboards.md`
