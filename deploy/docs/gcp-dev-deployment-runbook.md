# Development Deployment Runbook

## Goal

Create the lowest-cost practical `dev` environment in the dedicated
`griidai-dev` GCP project so you can verify workflows without carrying the full
preprod footprint.

The checked-in `dev` profile is intentionally lighter than preprod:

- project: `griidai-dev`
- network: dedicated custom VPC in the dedicated dev project
- API: Cloud Run, `min=0`, `max=1`, `1 vCPU`, `2Gi`
- web: Cloud Run, `min=0`, `max=1`, `1 vCPU`, `512Mi`
- worker pools: one small `light` pool that consumes both `light` and `heavy`
  queues, plus one small `beat` pool
- Flower: optional, `min=0`
- observability VM: disabled
- global edge: disabled
- vector and raster tiles: optional and scale-to-zero

One important constraint:

- Cloud Run services in dev are configured with `min-instances=0`
- Cloud Run worker pools do not use the same min/max model, so the lowest
  practical background footprint is one `celery-light` pool and one `celery-beat`
  pool
- `celery-heavy` is disabled, and `celery-light` consumes both `light` and
  `heavy` queues

Run all commands from the backend repository root.

## Files to review

Review these files before the first deployment:

- `deploy/env/dev/config.env`
- `deploy/env/dev/app.env`
- `deploy/env/dev/worker.env`
- `deploy/env/dev/web.env.production`
- `deploy/env/dev/secret-values.env`
- `deploy/env/common/vectortiles.dev.env`
- `deploy/env/common/rastertiles.dev.env`

Key dev assumptions already checked into config:

```bash
PROJECT_ID="griidai-dev"
EXPECTED_PROJECT_ID="griidai-dev"
USE_CUSTOM_VPC="true"
REQUIRE_CUSTOM_VPC="true"
REQUIRE_DEDICATED_PRIVATE_VPC="true"
NETWORK="${RESOURCE_PREFIX}-vpc"
SUBNET="${RESOURCE_PREFIX}-private-subnet"
OBSERVABILITY_ENABLED="false"
GLOBAL_EDGE_ENABLED="false"
ENABLE_CELERY_HEAVY_POOL="false"
```

## Recommended deployment approach

For the lowest standing cost, deploy the dev stack in two layers:

1. core application layer
   - API
   - worker pools
2. optional support layer
   - hosted web service
   - Flower
   - vector and raster tile services

This keeps you from paying for extra services while you are only validating API
and background-job workflows.

## 1. Review dev URLs and hostnames

The checked-in dev env files currently assume these public hostnames:

- `https://dev-app.griidai.com`
- `https://dev-api.griidai.com`
- `https://dev-vtiles.griidai.com`
- `https://dev-rtiles.griidai.com`
- `https://dev-docs.griidai.com`

If you are not wiring custom dev domains yet, the cheapest path is:

- deploy the API and workers first
- verify backend workflows
- optionally use the local frontend on `http://localhost:5173` against the dev
  API

If you later want the hosted web service to work from a custom domain, keep the
checked-in values or replace them with your final dev hostnames before building
the frontend.

## 2. Bootstrap the development project

Run:

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh dev
```

This creates or ensures:

- dedicated dev VPC and subnet
- private services access for Cloud SQL
- Cloud Router and Cloud NAT for the dedicated VPC
- Cloud SQL with private IP
- Memorystore with private IP
- Artifact Registry repo
- deployment bucket
- runtime and deployer service accounts
- Secret Manager placeholders

Because `dev` now uses a dedicated custom VPC, bootstrap will create the
network resources in `griidai-dev` before it creates the stateful services.
`OBSERVABILITY_ENABLED=false` still keeps the observability VM out of the dev
rollout.

## 3. Sync env files and secret seed values

Run:

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh dev
```

This uploads:

- `app.env`
- `worker.env`
- `web.env.production`
- secret seed values from `secret-values.env`

## 4. Build and deploy the cheapest core stack

Build the API and worker images:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh dev api
bash deploy/scripts/gcp/03_build_and_push_images.sh dev workers
```

Deploy the API and worker pools:

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh dev
bash deploy/scripts/gcp/05_deploy_workers.sh dev
```

At this point you can already validate:

- authentication and API flows
- Celery queue execution
- heavy-queue work through the shared `celery-light` worker
- Batch / Cloud Run job dispatch
- storage, Cloud SQL, and Redis integration

## 5. Optional: deploy Flower for queue visibility

If you want queue and worker inspection:

```bash
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh dev
```

Flower is configured with `min=0`, so it does not keep a warm instance alive
when idle.

## 6. Optional: deploy the hosted web frontend

Build and deploy the web service:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh dev web
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh dev
```

Important:

- the current `dev` web config assumes `VITE_API_BASE_URL=https://dev-api.griidai.com/api/v1`
- if you are not mapping `dev-api.griidai.com`, update both of these files first:
  - `deploy/env/dev/config.env`
  - `deploy/env/dev/web.env.production`

Then resync the env secret and rebuild/deploy the web service:

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh dev
bash deploy/scripts/gcp/03_build_and_push_images.sh dev web
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh dev
```

If you use a different hosted frontend origin than `dev-app.griidai.com`, also
update `deploy/env/dev/app.env` so `ALLOWED_ORIGINS` and `FRONTEND_URL` match.

## 7. Optional: deploy tile services

Build and deploy tiles only when you need them:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh dev tiles
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh dev
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh dev
```

The dev tile profile is intentionally capped:

- vector origin: `1 vCPU`, `1Gi`, `max=1`
- vector gateway: `max=1`
- raster origin: `1 vCPU`, `2Gi`, `max=1`
- raster gateway: `max=1`

and all tile services keep `min-instances=0`.

## 8. Inventory the dev environment

Run:

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh dev
```

## 9. One-command full rollout

If you want the full dev stack after you finish reviewing the env files:

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh dev
```

That will deploy:

- API
- web
- workers
- Flower
- vector tiles
- raster tiles

It will skip the observability VM because `OBSERVABILITY_ENABLED=false`.

## 10. Verification commands

### API

```bash
gcloud run services describe griidai-dev-api \
  --project=griidai-dev \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Workers

```bash
gcloud beta run worker-pools describe griidai-dev-celery-light \
  --project=griidai-dev \
  --region=us-east1 \
  --format='yaml(spec.template.containers,status)'
```

### Web

```bash
gcloud run services describe griidai-dev-web \
  --project=griidai-dev \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Flower

```bash
gcloud run services describe griidai-dev-flower \
  --project=griidai-dev \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Cloud SQL

```bash
gcloud sql instances describe griidai-dev-postgres \
  --project=griidai-dev \
  --format='yaml(name,region,settings.ipConfiguration.privateNetwork,state)'
```

### Redis

```bash
gcloud redis instances describe griidai-dev-redis \
  --project=griidai-dev \
  --region=us-east1 \
  --format='yaml(name,tier,host,port,state)'
```

## Cheapest useful command set

If your immediate goal is only to validate backend workflows with minimum spend,
this is the shortest recommended command sequence:

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh dev
bash deploy/scripts/gcp/02_sync_secret_env_files.sh dev
bash deploy/scripts/gcp/03_build_and_push_images.sh dev api
bash deploy/scripts/gcp/03_build_and_push_images.sh dev workers
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh dev
bash deploy/scripts/gcp/05_deploy_workers.sh dev
```

Add Flower, web, and tiles only when you need them.
