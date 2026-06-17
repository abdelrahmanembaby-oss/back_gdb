# GCP Deployment Execution Guide

## Purpose

This is the step-by-step operator guide for deploying:

- the FastAPI backend
- Celery workers and beat
- Flower
- Cloud SQL PostgreSQL
- Memorystore Redis
- the React/Vite frontend from `GriidAi-Frontend`

All backend stateful resources are deployed into a dedicated custom VPC.

## Repositories involved

### Backend deployment repository

Path:

```bash
/Users/prem/Documents/code_codex/GriidAi/prod_deployment
```

Used for:

- infrastructure bootstrap
- API deployment
- worker deployment
- backend GitHub Actions
- deployment documentation

### Frontend application repository

Path:

```bash
/Users/prem/Documents/code_codex/GriidAi/GriidAi-Frontend
```

Used for:

- React/Vite source code
- frontend Docker image build context
- frontend GitHub Actions workflow

## Before you start

Run all commands from the backend deployment repo unless the guide explicitly says otherwise:

```bash
cd /Users/prem/Documents/code_codex/GriidAi/prod_deployment
```

Authenticate locally:

```bash
gcloud auth login
gcloud auth application-default login
```

Create and load the deployment config:

```bash
cp scripts/gcp/config.env.example scripts/gcp/config.env

set -a
source scripts/gcp/config.env
set +a
```

## Step 1: Fill `scripts/gcp/config.env`

Update at least these values:

```bash
PROJECT_ID="your-project-id"
REGION="us-east1"
ZONE="us-east1-b"

NETWORK="griidai-vpc"
SUBNET="griidai-private-subnet"
SUBNET_CIDR="10.20.0.0/24"
SQL_PRIVATE_RANGE_NAME="griidai-sql-range"
SQL_PRIVATE_RANGE_PREFIX_LENGTH="16"

MEMORYSTORE_INSTANCE="griidai-redis"
MEMORYSTORE_SIZE_GB="1"
MEMORYSTORE_TIER="basic"

SQL_INSTANCE_NAME="griidai-postgres"
SQL_DATABASE_VERSION="POSTGRES_16"
SQL_EDITION="ENTERPRISE"
SQL_CPU="1"
SQL_MEMORY_MB="3840"
SQL_TIER=""
SQL_STORAGE_SIZE_GB="20"
SQL_DATABASE_NAME="griidai"
SQL_DATABASE_USER="griidai_app"
SQL_DATABASE_PORT="5432"
SQL_DB_PASSWORD_SECRET="griidai-postgres-password-prod"

ARTIFACT_REPO="griidai-images"
IMAGE_TAG="latest"

APP_ENV_SECRET="griidai-app-env-prod"
WORKER_ENV_SECRET="griidai-worker-env-prod"
WEB_BUILD_ENV_SECRET="griidai-web-build-env-prod"

RUN_SERVICE_NAME="griidai-api"
RUN_INGRESS="all"
RUN_VPC_EGRESS="private-ranges-only"
WEB_SERVICE_NAME="griidai-web"
WEB_INGRESS="all"
WEB_VPC_EGRESS="private-ranges-only"
FRONTEND_API_BASE_URL="https://griidai-api.example.com/api/v1"
WEB_ALLOW_UNAUTHENTICATED="true"

WORKER_RUNTIME="vm"
WORKER_VM_NAME="griidai-workers-1"
CELERY_LIGHT_WORKER_POOL_NAME="griidai-celery-light"
CELERY_HEAVY_WORKER_POOL_NAME="griidai-celery-heavy"
CELERY_BEAT_WORKER_POOL_NAME="griidai-celery-beat"

FLOWER_SERVICE_NAME="griidai-flower"
FLOWER_ALLOW_UNAUTHENTICATED="false"
FLOWER_INGRESS="all"

WEB_BUILD_CONTEXT="../GriidAi-Frontend"
WEB_DOCKERFILE="../GriidAi-Frontend/Dockerfile"

GITHUB_OWNER="your-github-owner"
GITHUB_REPO="your-backend-or-deployment-repo-name"
GITHUB_FRONTEND_REPO="GriidAi-Frontend"
WIF_POOL_ID="github-actions-pool"
WIF_PROVIDER_ID="github-actions-provider"
```

Important:

- `WEB_BUILD_CONTEXT` should point to the actual frontend repo.
- `FRONTEND_API_BASE_URL` should be the public API base URL used by the frontend.
- Keep the backend and workers in the dedicated VPC. The frontend Cloud Run service stays public.
- Attaching Cloud Run services to `griidai-vpc` controls outbound traffic to private backends. A browser-based frontend still calls the API through the configured public API URL unless you add a server-side proxy or a load-balanced private service path.
- For low-cost PostgreSQL on `POSTGRES_16`, use `SQL_EDITION="ENTERPRISE"` with `SQL_CPU="1"` and `SQL_MEMORY_MB="3840"`.
- Only use `SQL_TIER` when you intentionally choose `SQL_EDITION="ENTERPRISE_PLUS"` and set a valid predefined tier such as `db-perf-optimized-N-2`.
- Keep `WORKER_RUNTIME="vm"` unless your Celery tasks are stateless and no longer depend on local `/app/workspace` or `/app/logs`.
- The tile deployment scripts under `tileserver/` should use the same `NETWORK` and `SUBNET` values so public gateways and internal origins attach to the same VPC.

## Step 2: Prepare env files

Create or update these files:

- `app.env`
- `worker.env`
- optional `web.env.production`

Recommended use:

- `app.env`: FastAPI runtime values.
- `worker.env`: Celery and Flower runtime values.
- `web.env.production`: frontend build-time variables like map keys.

Do not hardcode these infrastructure values in the files:

- Redis host and Celery broker URLs
- PostgreSQL host
- PostgreSQL URL
- frontend API base URL

The scripts append those automatically from GCP resource discovery and config.

## Step 3: Bootstrap GCP infrastructure

Run:

```bash
bash scripts/gcp/01_bootstrap_gcp.sh scripts/gcp/config.env
```

This creates or ensures:

- dedicated custom VPC
- private subnet with Private Google Access
- Cloud Router and Cloud NAT for private VM egress
- VPC Flow Logs
- service networking range for Cloud SQL private IP
- Memorystore Redis
- Cloud SQL PostgreSQL
- PostgreSQL database
- PostgreSQL application user
- Artifact Registry
- runtime service account
- Secret Manager placeholders
- IAP SSH firewall rule for the worker VM

Verify the main resources:

```bash
gcloud redis instances describe "$MEMORYSTORE_INSTANCE" --region "$REGION"
```

```bash
gcloud sql instances describe "$SQL_INSTANCE_NAME"
```

```bash
gcloud sql databases list --instance "$SQL_INSTANCE_NAME"
```

## Step 4: Upload env files to Secret Manager

If you have frontend build variables:

```bash
bash scripts/gcp/02_sync_secret_env_files.sh scripts/gcp/config.env ./app.env ./worker.env ./web.env.production
```

If you do not:

```bash
bash scripts/gcp/02_sync_secret_env_files.sh scripts/gcp/config.env ./app.env ./worker.env
```

Verify:

```bash
gcloud secrets list
```

## Step 5: Build and push backend images

Build API, Celery, and Flower:

```bash
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env api
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env workers
```

Or build everything including frontend from the sibling frontend repo:

```bash
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env all
```

Verify images:

```bash
gcloud artifacts docker images list "$REGION-docker.pkg.dev/$PROJECT_ID/$ARTIFACT_REPO"
```

## Step 6: Deploy the API

Run:

```bash
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
```

This deployment:

- pulls env values from `APP_ENV_SECRET`
- injects Memorystore Redis values
- injects Cloud SQL PostgreSQL values
- deploys the FastAPI image to Cloud Run
- attaches Cloud Run egress to the dedicated VPC/subnet

Check the service URL:

```bash
gcloud run services describe "$RUN_SERVICE_NAME" \
  --region "$REGION" \
  --format='value(status.url)'
```

Check health:

```bash
curl -f "$(gcloud run services describe "$RUN_SERVICE_NAME" \
  --region "$REGION" \
  --format='value(status.url)')/api/v1/health"
```

## Cleanup the production stack

When you need to remove only the production resources created by these scripts, use the cleanup guide:

- [gcp-production-cleanup-guide.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-production-cleanup-guide.md)

For the module communication and environment variable reference, see:

- [gcp-module-communication-env-reference.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-module-communication-env-reference.md)

## Step 7: Deploy the frontend

If you built the frontend image already with `03_build_and_push_images.sh`, deploy it with:

```bash
bash scripts/gcp/08_deploy_frontend_cloud_run.sh scripts/gcp/config.env
```

This deploys the frontend Cloud Run service using the image:

```bash
$REGION-docker.pkg.dev/$PROJECT_ID/$ARTIFACT_REPO/frontend:$IMAGE_TAG
```

Check the frontend URL:

```bash
gcloud run services describe "$WEB_SERVICE_NAME" \
  --region "$REGION" \
  --format='value(status.url)'
```

## Step 8: Deploy workers and beat

Run:

```bash
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
```

If `WORKER_RUNTIME="vm"`, this creates or updates a private worker VM with:

- no external IP
- IAP-only SSH access
- Cloud SQL and Memorystore private connectivity
- Docker Compose worker stack

If `WORKER_RUNTIME="worker-pools"`, this deploys:

- one Cloud Run worker pool for `celery-light`
- one Cloud Run worker pool for `celery-heavy`
- one Cloud Run worker pool for `celery-beat`

Use the worker-pool mode only when the Celery runtime is stateless or when workspace and log storage have already been moved out of the container.

If you are using the VM path, check the containers:

```bash
gcloud compute ssh "$WORKER_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo docker compose --env-file /opt/griidai/.env -f /opt/griidai/docker-compose.workers.yml ps"
```

Check logs:

```bash
gcloud compute ssh "$WORKER_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo docker compose --env-file /opt/griidai/.env -f /opt/griidai/docker-compose.workers.yml logs --tail=150"
```

If you are using the worker-pool path, check the worker pools:

Run:

```bash
gcloud beta run worker-pools describe "$CELERY_LIGHT_WORKER_POOL_NAME" --region "$REGION"
gcloud beta run worker-pools describe "$CELERY_HEAVY_WORKER_POOL_NAME" --region "$REGION"
gcloud beta run worker-pools describe "$CELERY_BEAT_WORKER_POOL_NAME" --region "$REGION"
```

## Step 9: Deploy Flower

Run:

```bash
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
```

This deploys Flower as a separate Cloud Run service with:

- Memorystore connectivity through the dedicated VPC
- Cloud Run IAM authentication by default
- a small always-available admin surface without coupling it to worker rollout

Check the URL:

```bash
gcloud run services describe "$FLOWER_SERVICE_NAME" \
  --region "$REGION" \
  --format='value(status.url)'
```

## Step 10: Scale workers

Example:

```bash
bash scripts/gcp/06_scale_workers.sh 4 2 scripts/gcp/config.env
```

That scales to:

- 4 light workers
- 2 heavy workers

## Step 11: Bootstrap backend GitHub Actions identity

Run:

```bash
bash scripts/gcp/07_bootstrap_github_actions_identity.sh scripts/gcp/config.env
```

This prints:

- the Workload Identity Provider path
- the deployer service account email

Save those in GitHub secrets for backend and frontend workflows.

The bootstrap script reads these values from `scripts/gcp/config.env`:

- `GITHUB_OWNER`
- `GITHUB_REPO`
- `GITHUB_FRONTEND_REPO`
- `WIF_POOL_ID`
- `WIF_PROVIDER_ID`

## Step 12: Configure backend repo GitHub Actions

This repo already contains:

- [deploy-api.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/.github/workflows/deploy-api.yml)
- [deploy-workers.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/.github/workflows/deploy-workers.yml)

Configure these GitHub repository secrets:

- `GCP_WIF_PROVIDER`
- `GCP_DEPLOYER_SERVICE_ACCOUNT`

Configure these repository variables:

- `GCP_PROJECT_ID`
- `GCP_REGION`
- `GCP_ZONE`
- `GCP_NETWORK`
- `GCP_SUBNET`
- `GCP_MEMORYSTORE_INSTANCE`
- `GCP_SQL_INSTANCE_NAME`
- `GCP_SQL_DATABASE_NAME`
- `GCP_SQL_DATABASE_USER`
- `GCP_SQL_DATABASE_PORT`
- `GCP_SQL_DB_PASSWORD_SECRET`
- `GCP_ARTIFACT_REPO`
- `GCP_APP_ENV_SECRET`
- `GCP_WORKER_ENV_SECRET`
- `GCP_RUNTIME_SA_NAME`
- `GCP_RUN_SERVICE_NAME`
- `GCP_RUN_MIN_INSTANCES`
- `GCP_RUN_MAX_INSTANCES`
- `GCP_RUN_CPU`
- `GCP_RUN_MEMORY`
- `GCP_RUN_CONCURRENCY`
- `GCP_RUN_TIMEOUT`
- `GCP_RUN_INGRESS`
- `GCP_RUN_VPC_EGRESS`
- `GCP_ALLOW_UNAUTHENTICATED`
- `GCP_WORKER_VM_NAME`
- `GCP_WORKER_MACHINE_TYPE`
- `GCP_WORKER_DISK_SIZE_GB`
- `GCP_WORKER_NETWORK_TAG`
- `GCP_WORKER_RUNTIME`
- `GCP_CELERY_LIGHT_CONCURRENCY`
- `GCP_CELERY_HEAVY_CONCURRENCY`
- `GCP_CELERY_LIGHT_WORKER_POOL_NAME`
- `GCP_CELERY_HEAVY_WORKER_POOL_NAME`
- `GCP_CELERY_BEAT_WORKER_POOL_NAME`
- `GCP_WORKER_POOL_LIGHT_INSTANCES`
- `GCP_WORKER_POOL_HEAVY_INSTANCES`
- `GCP_WORKER_POOL_BEAT_INSTANCES`
- `GCP_WORKER_POOL_LIGHT_CPU`
- `GCP_WORKER_POOL_LIGHT_MEMORY`
- `GCP_WORKER_POOL_HEAVY_CPU`
- `GCP_WORKER_POOL_HEAVY_MEMORY`
- `GCP_WORKER_POOL_BEAT_CPU`
- `GCP_WORKER_POOL_BEAT_MEMORY`
- `GCP_FLOWER_SERVICE_NAME`
- `GCP_FLOWER_RUN_MIN_INSTANCES`
- `GCP_FLOWER_RUN_MAX_INSTANCES`
- `GCP_FLOWER_RUN_CPU`
- `GCP_FLOWER_RUN_MEMORY`
- `GCP_FLOWER_RUN_CONCURRENCY`
- `GCP_FLOWER_RUN_TIMEOUT`
- `GCP_FLOWER_ALLOW_UNAUTHENTICATED`
- `GCP_FLOWER_INGRESS`
- `GCP_FLOWER_SESSION_AFFINITY`
- `GCP_FLOWER_VPC_EGRESS`

Configure this additional repository secret:

- `GCP_FLOWER_BASIC_AUTH`

## Step 13: Configure frontend repo GitHub Actions

Copy the workflow template:

- [templates-deploy-frontend-repo.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/templates-deploy-frontend-repo.yml)

into the frontend repo as:

```bash
../GriidAi-Frontend/.github/workflows/deploy-frontend.yml
```

Then configure the frontend repo with:

### Secrets

- `GCP_WIF_PROVIDER`
- `GCP_DEPLOYER_SERVICE_ACCOUNT`

### Variables

- `GCP_PROJECT_ID`
- `GCP_REGION`
- `GCP_ARTIFACT_REPO`
- `GCP_WEB_SERVICE_NAME`
- `GCP_WEB_RUN_MIN_INSTANCES`
- `GCP_WEB_RUN_MAX_INSTANCES`
- `GCP_WEB_RUN_CPU`
- `GCP_WEB_RUN_MEMORY`
- `GCP_WEB_RUN_CONCURRENCY`
- `GCP_NETWORK`
- `GCP_SUBNET`
- `GCP_WEB_INGRESS`
- `GCP_WEB_VPC_EGRESS`
- `GCP_WEB_ALLOW_UNAUTHENTICATED`
- `GCP_FRONTEND_API_BASE_URL`
- `GCP_RUNTIME_SA_NAME`
- `GCP_WEB_BUILD_ENV_SECRET`

## Step 14: Validate the full deployment

Run:

```bash
gcloud run services list --region "$REGION"
```

```bash
gcloud compute instances list --filter="name=$WORKER_VM_NAME"
```

```bash
gcloud beta run worker-pools describe "$CELERY_LIGHT_WORKER_POOL_NAME" --region "$REGION"
```

```bash
gcloud redis instances list --region "$REGION"
```

```bash
gcloud sql instances list
```

Then verify:

1. Frontend loads successfully.
2. Frontend can call the API.
3. API health endpoint returns success.
4. API can read and write Cloud SQL.
5. API can enqueue Celery tasks into Memorystore.
6. Workers consume tasks.
7. Flower shows active workers.

## Common update flows

### Backend code changed

```bash
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env api
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
```

### Worker code changed

```bash
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env workers
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
```

### Frontend code changed

```bash
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env web
bash scripts/gcp/08_deploy_frontend_cloud_run.sh scripts/gcp/config.env
```

### Only env files changed

```bash
bash scripts/gcp/02_sync_secret_env_files.sh scripts/gcp/config.env ./app.env ./worker.env ./web.env.production
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
bash scripts/gcp/08_deploy_frontend_cloud_run.sh scripts/gcp/config.env
```

### Database password rotated

Update the secret, then rerun bootstrap and redeploy API and workers:

```bash
printf 'new-strong-password' | gcloud secrets versions add "$SQL_DB_PASSWORD_SECRET" --data-file=-

bash scripts/gcp/01_bootstrap_gcp.sh scripts/gcp/config.env
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
```

## Full first-time deployment command sequence

```bash
cd /Users/prem/Documents/code_codex/GriidAi/prod_deployment

cp scripts/gcp/config.env.example scripts/gcp/config.env

set -a
source scripts/gcp/config.env
set +a

bash scripts/gcp/01_bootstrap_gcp.sh scripts/gcp/config.env
bash scripts/gcp/02_sync_secret_env_files.sh scripts/gcp/config.env ./app.env ./worker.env ./web.env.production
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env all
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
bash scripts/gcp/08_deploy_frontend_cloud_run.sh scripts/gcp/config.env
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
bash scripts/gcp/07_bootstrap_github_actions_identity.sh scripts/gcp/config.env
```
