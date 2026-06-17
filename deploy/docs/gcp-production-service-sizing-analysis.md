# GCP Production Service Sizing Analysis

This document summarizes the current production deployment sizing derived from:

- `deploy/env/prod/config.env`
- `deploy/env/prod/app.env`
- `deploy/env/prod/worker.env`
- `deploy/scripts/gcp/04_deploy_cloud_run_api.sh`
- `deploy/scripts/gcp/05_deploy_workers_worker_pools.sh`
- `deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh`
- `deploy/scripts/gcp/11_deploy_flower_cloud_run.sh`
- `Dockerfile`
- `Dockerfile.celery`
- `Dockerfile.flower`
- `../GriidAi-Frontend/Dockerfile`
- `../GriidAi-Frontend/nginx.conf`

The goal is to make the production resource plan easy to review before changing CPU, memory, per-instance concurrency, or process counts.

## Assumptions

- This analysis reflects the **current production deployment scripts and env files**, not observed runtime metrics.
- Only the FastAPI API service explicitly defines **Uvicorn workers** in this repo.
- The frontend uses **Nginx**, not Uvicorn.
- Celery worker pools use **Celery prefork processes**, not Uvicorn workers.
- Flower is a monitoring UI process, not a Uvicorn service.
- Worker pools are **manually scaled instance counts**, not request-autoscaled Cloud Run services.

## Current Production Sizing

| Surface | Deployed resource | Script / source of truth | Process model | Current process / worker count | Current instance sizing | Current scaling | Effective warm capacity | Effective max capacity | Notes |
|---|---|---|---|---:|---|---|---|---|---|
| FastAPI API | `griidai-prod-api` | `04_deploy_cloud_run_api.sh`, `deploy/env/prod/config.env`, `Dockerfile` | Uvicorn multi-process | **4 Uvicorn workers per instance** (`UVICORN_WORKERS=4` default from `Dockerfile`) | `2 vCPU`, `4Gi`, Cloud Run concurrency `8`, timeout `900s` | min `1`, max `12` | `4` Uvicorn workers and up to `8` concurrent requests | `48` Uvicorn workers and up to `96` concurrent requests | Current API is oversubscribed at `4 workers / 2 vCPU`. |
| Frontend web | `griidai-prod-web` | `08_deploy_frontend_cloud_run.sh`, `deploy/env/prod/config.env`, `../GriidAi-Frontend/Dockerfile` | Nginx static origin | **No Uvicorn workers**. Nginx worker count is not set in repo config. | `1 vCPU`, `512Mi`, Cloud Run concurrency `80` | min `1`, max `6` | `1` warm Cloud Run instance | `6` instances | CDN should absorb most traffic; origin should mainly serve SPA shell and cache misses. |
| Celery light pool | `griidai-prod-celery-light` | `05_deploy_workers_worker_pools.sh`, `deploy/env/prod/config.env`, `deploy/env/prod/worker.env` | Celery prefork worker pool | **4 Celery processes per instance** (`--concurrency=4`) | `2 vCPU`, `4Gi` | `2` worker-pool instances | `8` Celery worker processes | `8` Celery worker processes | Fixed capacity because worker pools do not autoscale by request volume. |
| Celery heavy pool | `griidai-prod-celery-heavy` | `05_deploy_workers_worker_pools.sh`, `deploy/env/prod/config.env`, `deploy/env/prod/worker.env` | Celery prefork worker pool | **2 Celery processes per instance** (`--concurrency=2`) | `2 vCPU`, `6Gi` | `2` worker-pool instances | `4` Celery worker processes | `4` Celery worker processes | Best aligned pool today: `1 process / vCPU`. |
| Celery beat pool | `griidai-prod-celery-beat` | `05_deploy_workers_worker_pools.sh`, `deploy/env/prod/config.env` | Celery beat scheduler | **1 beat scheduler process per instance** | `1 vCPU`, `1Gi` | `1` worker-pool instance | `1` scheduler | `1` scheduler | Scheduler only; no parallel task execution pool here. |
| Flower | `griidai-prod-flower` | `11_deploy_flower_cloud_run.sh`, `deploy/env/prod/config.env`, `Dockerfile.flower` | Flower web UI | **No Uvicorn workers** | `1 vCPU`, `1Gi`, Cloud Run concurrency `20`, timeout `3600s` | min `0`, max `1` | `0-1` instance | `1` instance | Operational UI only; not in the request-critical path. |

## Supplemental Production Cloud Run Services

These are not the primary focus of this analysis, but they are part of the production Cloud Run footprint.

| Surface | Process model | Current sizing | Scaling | Worker count signal in repo | Recommendation |
|---|---|---|---|---|---|
| Vector origin | `go-pmtiles` server | `4 vCPU`, `8Gi` | min `0`, max `4` | No Uvicorn | Keep as-is initially because it scales to zero and is not always hot. |
| Vector gateway | custom gateway container | `1 vCPU`, `512Mi` | min `0`, max `8` | No Uvicorn signal in repo | Keep as-is initially; raise max instances before CPU/memory. |
| Raster origin | TiTiler-style Python service | `2 vCPU`, `4Gi`, concurrency `30` | min `0`, max `4` | `WEB_CONCURRENCY=1` is passed at deploy time | Watch carefully under real raster traffic; a single app worker with high Cloud Run concurrency can queue heavily. |
| Raster gateway | TiTiler-style Python service | `1 vCPU`, `512Mi`, concurrency `100` | min `0`, max `8` | `WEB_CONCURRENCY=1` is passed at deploy time | Keep initially, but reduce Cloud Run concurrency before increasing CPU if p95 latency rises. |

## Recommended Optimization Plan

| Surface | Current setting | Suggested setting | Priority | Why this is the best next move |
|---|---|---|---|---|
| FastAPI API | `UVICORN_WORKERS=4` on `2 vCPU` / `4Gi` | **Change to `UVICORN_WORKERS=2`** | High | This is the cleanest optimization. It reduces CPU oversubscription, reduces per-instance memory duplication, and still uses both vCPUs. |
| FastAPI API | `RUN_MIN_INSTANCES=1` | **Change to `RUN_MIN_INSTANCES=2`** if low latency is the main goal | High | Production comments already say warm capacity should be `2`, but current config is `1`. Raising warm instances is the simplest latency improvement without changing code or request concurrency. |
| FastAPI API | Cloud Run concurrency `8` | **Keep `8` first**, then test `4` only if p95 latency stays high | Medium | `8` is already a conservative Cloud Run concurrency for Python. Lowering to `4` is a good second lever if instances show CPU contention or request queuing. |
| FastAPI API | `2 vCPU`, `4Gi` | **Keep initially** | Medium | First scale-out lever should be `max instances` and worker count cleanup, not bigger instances. Increase CPU only after metrics prove CPU saturation. |
| Frontend web | `1 vCPU`, `512Mi`, concurrency `80` | **Keep as-is** | High | This service is static Nginx behind CDN. There is no sign in the repo that frontend origin needs more CPU, more memory, or more internal workers today. |
| Frontend web | max instances `6` | **Keep `6` initially** | Low | CDN should shield the origin. Lowering the cap may save cost, but it is not a performance optimization. |
| Celery light pool | concurrency `4` on `2 vCPU` / `4Gi` | **Keep `4` initially**, test `3` if CPU-bound queue latency appears | Medium | Light pool likely contains shorter and more I/O-mixed tasks. `4` is acceptable if queue tasks are mostly waiting on DB, network, or disk. If CPU-heavy work drifts into this queue, `3` is safer. |
| Celery heavy pool | concurrency `2` on `2 vCPU` / `6Gi` | **Keep as-is** | High | This is the best-balanced pool in production today. It matches CPU count well and leaves more memory per task than the light pool. |
| Celery heavy pool | `6Gi` memory | **Raise to `8Gi` before increasing CPU** if heavy jobs OOM | High | Heavy queues are more likely to be memory-bound than CPU-bound because of GDAL, raster, DuckDB, and artifact processing patterns. |
| Celery beat pool | `1 vCPU`, `1Gi` | **Keep as-is** | Low | Beat is small and operationally simple; the savings from squeezing it are minor. |
| Flower | concurrency `20` | **Reduce to `10`** | Medium | Flower is an operator UI, not a user-facing hot path. Lower concurrency reduces needless per-instance load without affecting business throughput. |

## Recommended Target Configuration

This is the suggested next production baseline before any metric-driven second round of tuning.

| Surface | Suggested target |
|---|---|
| FastAPI API | `UVICORN_WORKERS=2`, `RUN_MIN_INSTANCES=2`, `RUN_MAX_INSTANCES=12`, `RUN_CPU=2`, `RUN_MEMORY=4Gi`, `RUN_CONCURRENCY=8` |
| Frontend web | `WEB_RUN_MIN_INSTANCES=1`, `WEB_RUN_MAX_INSTANCES=6`, `WEB_RUN_CPU=1`, `WEB_RUN_MEMORY=512Mi`, `WEB_RUN_CONCURRENCY=80` |
| Celery light pool | `WORKER_POOL_LIGHT_INSTANCES=2`, `WORKER_POOL_LIGHT_CPU=2`, `WORKER_POOL_LIGHT_MEMORY=4Gi`, `CELERY_LIGHT_CONCURRENCY=4` |
| Celery heavy pool | `WORKER_POOL_HEAVY_INSTANCES=2`, `WORKER_POOL_HEAVY_CPU=2`, `WORKER_POOL_HEAVY_MEMORY=6Gi`, `CELERY_HEAVY_CONCURRENCY=2` |
| Celery beat pool | `WORKER_POOL_BEAT_INSTANCES=1`, `WORKER_POOL_BEAT_CPU=1`, `WORKER_POOL_BEAT_MEMORY=1Gi` |
| Flower | `FLOWER_RUN_MIN_INSTANCES=0`, `FLOWER_RUN_MAX_INSTANCES=1`, `FLOWER_RUN_CPU=1`, `FLOWER_RUN_MEMORY=1Gi`, `FLOWER_RUN_CONCURRENCY=10` |

## Technical Explanation Behind the Suggestions

| Topic | Explanation |
|---|---|
| Why reduce API Uvicorn workers from `4` to `2`? | The API container currently gives `2 vCPU` to an instance but starts `4` Python worker processes. That increases context switching, duplicates Python memory state four times, and can amplify DB-pool pressure. Two workers is a cleaner fit for a `2 vCPU` Cloud Run instance. |
| Why not increase API CPU first? | Production comments in `config.env` already follow the right order: scale out first, then scale up. The current API shape is not obviously under-provisioned on raw CPU; it is more obviously over-provisioned on process count. |
| Why keep frontend web unchanged? | The frontend is built static and served by Nginx. It is also fronted by Global HTTPS Load Balancing and Cloud CDN, so the origin should handle only a fraction of total user traffic. More origin CPU or more internal worker tuning is unlikely to help before real origin metrics prove a need. |
| Why is the light Celery pool less clear-cut than the API? | Celery concurrency depends on the task mix. If tasks are I/O-heavy, a little oversubscription can be okay. If tasks are CPU-heavy or memory-heavy, more processes per vCPU hurts throughput. The right light-pool answer depends on actual queue composition. |
| Why keep heavy pool at `2` concurrency? | Heavy tasks are the most likely to be CPU- and memory-intensive. Matching concurrency to vCPU count is the safest default. |
| Why raise heavy-pool memory before CPU for OOM cases? | In this stack, heavy tasks likely fail because of data size and native-library memory footprint before they fail because of lack of raw compute. Memory is the first resource to fix for raster, DuckDB, and large artifact workloads. |
| Why lower Flower concurrency? | Flower is not a core business throughput service. Lowering its concurrency reduces operational load without affecting user-facing performance. |

## Important Observations

| Observation | Why it matters |
|---|---|
| Production comments say the API should keep warm capacity on `2` instances, but `RUN_MIN_INSTANCES` is currently `1`. | This is a direct mismatch between documented intent and actual deployment. If latency is the priority, align config to the documented intent. |
| The API service is the only production surface in this repo with an explicit Uvicorn worker count. | This means most process-count tuning should focus on API Uvicorn and Celery prefork concurrency, not on the frontend. |
| Worker pools have fixed instance counts. | Their capacity does not rise automatically with HTTP traffic. Queue depth and task latency must be watched separately from Cloud Run service traffic. |
| The frontend does not define custom Nginx worker tuning in repo config. | Frontend performance optimization should focus on CDN hit ratio, asset caching, and origin cold-start strategy before touching Nginx internals. |

## Suggested Rollout Order

| Step | Change | Risk | Expected effect |
|---|---|---|---|
| 1 | Set `UVICORN_WORKERS=2` for API | Low | Lower CPU oversubscription and memory duplication per API instance |
| 2 | Set `RUN_MIN_INSTANCES=2` for API | Low | Better first-byte latency and fewer cold-start penalties |
| 3 | Reduce Flower concurrency from `20` to `10` | Low | Lower operational load with no meaningful user-facing downside |
| 4 | Leave worker pool sizes unchanged for first pass | Low | Preserve current throughput while measuring real queue pressure |
| 5 | If API latency remains high, lower API Cloud Run concurrency from `8` to `4` before increasing CPU | Medium | Less per-instance queuing and faster scale-out |
| 6 | If heavy jobs OOM, raise heavy-pool memory from `6Gi` to `8Gi` before changing CPU | Medium | Better stability for data-heavy tasks |

## Final Recommendation

For the next production tuning pass, the highest-value changes are:

1. Change FastAPI from `4` Uvicorn workers to `2`.
2. Raise API minimum instances from `1` to `2` if low latency is the top priority.
3. Keep frontend web unchanged.
4. Keep Celery heavy pool unchanged.
5. Keep Celery light pool unchanged initially, but watch whether its queue is actually CPU-heavy.
6. Reduce Flower concurrency from `20` to `10`.
