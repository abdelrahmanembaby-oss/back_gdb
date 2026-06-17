# Create A New GCP Environment

This guide documents the exact files to create, the values to change, and the commands to run when adding a new environment such as `qa`, `staging`, or another isolated production-like stack.

## Goal

Create a new environment that:

- uses the same deployment system under `deploy/`
- gets isolated naming, secrets, bucket, Cloud SQL, Memorystore, and runtime services
- can use either a simple shared default-VPC path or a dedicated custom private VPC
- keeps tile settings in shared tile env files under `deploy/env/common`

## Example environment name

This guide uses `qa` as an example. Replace `qa` with your real environment name everywhere.

## 1. Create the environment folder

Run from the backend repo root:

```bash
mkdir -p deploy/env/qa
```

## 2. Choose the right baseline first

Use:

- `preprod` as the baseline for a non-production environment that still uses a dedicated project + dedicated custom VPC
- `prod` as the baseline only when you want a production-like isolated setup with global-edge defaults and larger resource sizing

### Dedicated non-production baseline

This is the recommended default for new environments that should behave like the current preprod posture. It uses a dedicated project and a dedicated custom VPC while keeping Cloud SQL, Redis, secrets, buckets, and service names isolated by environment.

```bash
cp deploy/env/preprod/config.env deploy/env/qa/config.env
cp deploy/env/preprod/app.env deploy/env/qa/app.env
cp deploy/env/preprod/worker.env deploy/env/qa/worker.env
cp deploy/env/preprod/web.env.production deploy/env/qa/web.env.production
cp deploy/env/preprod/secret-values.env deploy/env/qa/secret-values.env
cp deploy/env/preprod/prometheus.env deploy/env/qa/prometheus.env
cp deploy/env/preprod/grafana.env deploy/env/qa/grafana.env
cp deploy/env/common/vectortiles.preprod.env deploy/env/common/vectortiles.qa.env
cp deploy/env/common/rastertiles.preprod.env deploy/env/common/rastertiles.qa.env
```

### Production-like isolated baseline

Use this only when the new environment needs the same dedicated-project / dedicated-private-VPC posture as production.

```bash
cp deploy/env/prod/config.env deploy/env/qa/config.env
cp deploy/env/prod/app.env deploy/env/qa/app.env
cp deploy/env/prod/worker.env deploy/env/qa/worker.env
cp deploy/env/prod/web.env.production deploy/env/qa/web.env.production
cp deploy/env/prod/secret-values.env deploy/env/qa/secret-values.env
cp deploy/env/prod/prometheus.env deploy/env/qa/prometheus.env
cp deploy/env/prod/grafana.env deploy/env/qa/grafana.env
cp deploy/env/common/vectortiles.prod.env deploy/env/common/vectortiles.qa.env
cp deploy/env/common/rastertiles.prod.env deploy/env/common/rastertiles.qa.env
```

## 3. Update `deploy/env/qa/config.env`

At minimum, change these values:

```bash
PROJECT_ID="your-target-project"
EXPECTED_PROJECT_ID="your-target-project"
ENVIRONMENT="qa"
RESOURCE_PREFIX="${APP_NAME}-${ENVIRONMENT}"
LABEL_COST_CENTER="griidai-qa"
```

### Option A: simpler shared default-VPC environment

Use this for most non-production environments:

```bash
USE_CUSTOM_VPC="false"
REQUIRE_CUSTOM_VPC="false"
REQUIRE_DEDICATED_PRIVATE_VPC="false"
DEFAULT_VPC_NETWORK="default"
DEFAULT_VPC_SUBNET="${REGION}"
```

Notes:

- the scripts still create private-services access for Cloud SQL on the chosen VPC
- if you enable a private VM like the observability VM, the scripts also create the minimum Cloud Router / NAT resources needed for outbound package pulls
- you do not need to design a dedicated subnet plan for this mode

### Option B: dedicated custom private VPC

Use this for production-like or strongly isolated environments:

```bash
USE_CUSTOM_VPC="true"
REQUIRE_CUSTOM_VPC="true"
REQUIRE_DEDICATED_PRIVATE_VPC="true"

NETWORK="${RESOURCE_PREFIX}-vpc"
SUBNET="${RESOURCE_PREFIX}-private-subnet"
SUBNET_CIDR="10.22.0.0/24"
NAT_ROUTER_NAME="${RESOURCE_PREFIX}-router"
NAT_NAME="${RESOURCE_PREFIX}-nat"
SQL_PRIVATE_RANGE_NAME="${RESOURCE_PREFIX}-sql-range"
```

Continue with the environment-specific resource names:

```bash
MEMORYSTORE_INSTANCE="${RESOURCE_PREFIX}-redis"
SQL_INSTANCE_NAME="${RESOURCE_PREFIX}-postgres"
ARTIFACT_REPO="${RESOURCE_PREFIX}-images"

APP_ENV_SECRET="${RESOURCE_PREFIX}-app-env"
WORKER_ENV_SECRET="${RESOURCE_PREFIX}-worker-env"
WEB_BUILD_ENV_SECRET="${RESOURCE_PREFIX}-web-build-env"
FLOWER_BASIC_AUTH_SECRET="${RESOURCE_PREFIX}-flower-basic-auth"
VECTOR_API_KEYS_SECRET="${RESOURCE_PREFIX}-vectortiles-api-keys"
VECTOR_BUCKET_SECRET="${RESOURCE_PREFIX}-vectortiles-bucket"
RASTER_API_KEYS_SECRET="${RESOURCE_PREFIX}-rastertiles-api-keys"
RASTER_BUCKET_SECRET="${RESOURCE_PREFIX}-rastertiles-bucket"
SQL_DB_PASSWORD_SECRET="${RESOURCE_PREFIX}-sql-password"
PROMETHEUS_METRICS_TOKEN_SECRET="${RESOURCE_PREFIX}-prometheus-metrics-token"
GRAFANA_ADMIN_PASSWORD_SECRET="${RESOURCE_PREFIX}-grafana-admin-password"

RUNTIME_SA_NAME="${RESOURCE_PREFIX}-runtime"
DEPLOYER_SA_NAME="${RESOURCE_PREFIX}-github-deployer"

RUN_SERVICE_NAME="${RESOURCE_PREFIX}-api"
WEB_SERVICE_NAME="${RESOURCE_PREFIX}-web"
FLOWER_SERVICE_NAME="${RESOURCE_PREFIX}-flower"
CELERY_LIGHT_WORKER_POOL_NAME="${RESOURCE_PREFIX}-celery-light"
CELERY_HEAVY_WORKER_POOL_NAME="${RESOURCE_PREFIX}-celery-heavy"
CELERY_BEAT_WORKER_POOL_NAME="${RESOURCE_PREFIX}-celery-beat"
VECTOR_ORIGIN_SERVICE_NAME="${RESOURCE_PREFIX}-vectortiles-origin"
VECTOR_GATEWAY_SERVICE_NAME="${RESOURCE_PREFIX}-vectortiles-gateway"
RASTER_ORIGIN_SERVICE_NAME="${RESOURCE_PREFIX}-rastertiles-origin"
RASTER_GATEWAY_SERVICE_NAME="${RESOURCE_PREFIX}-rastertiles-gateway"

WIF_POOL_ID="${RESOURCE_PREFIX}-gha-pool"
WIF_PROVIDER_ID="${RESOURCE_PREFIX}-gha-provider"

OBSERVABILITY_VM_NAME="${RESOURCE_PREFIX}-observability"
OBSERVABILITY_NETWORK_TAG="${RESOURCE_PREFIX}-observability"
PROMETHEUS_ENV_FILE="prometheus.env"
GRAFANA_ENV_FILE="grafana.env"
VECTOR_TILE_ENV_FILE="../common/vectortiles.qa.env"
RASTER_TILE_ENV_FILE="../common/rastertiles.qa.env"
```

If the new environment will not run observability, set:

```bash
OBSERVABILITY_ENABLED="false"
```

## 4. Update the runtime env files

Edit:

- `deploy/env/qa/app.env`
- `deploy/env/qa/worker.env`
- `deploy/env/qa/web.env.production`
- `deploy/env/qa/secret-values.env`
- `deploy/env/qa/prometheus.env` when observability is enabled
- `deploy/env/qa/grafana.env` when observability is enabled

Typical changes:

- API base URLs
- frontend URLs
- OAuth callback origins
- SMTP and third-party API keys
- Flower basic auth
- Cloud SQL password seed
- vector and raster API keys

Do not add:

- `POSTGRES_HOST`
- `POSTGRES_URL`
- `REDIS_URL`
- `CELERY_BROKER_URL`
- `CELERY_RESULT_BACKEND`
- `GCS_BUCKET`

Those are injected by the deploy scripts.

## 5. Update the tile env files

Edit:

- `deploy/env/common/vectortiles.qa.env`
- `deploy/env/common/rastertiles.qa.env`

Typical changes:

- public tile domains
- allowed origins / referer hosts
- raster COG prefix
- scaling limits for tile services

## 6. Bootstrap infrastructure

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh qa
```

This creates or ensures:

- environment bucket
- Artifact Registry repo
- runtime service account
- deployer service account can be added later by the identity step
- Cloud SQL
- Memorystore
- Secret Manager placeholders
- dedicated VPC resources when `USE_CUSTOM_VPC=true`
- private-services access on the selected VPC in both modes
- minimum Cloud Router / NAT resources when the environment needs private VM egress

## 7. Sync secrets and env files

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh qa
```

## 8. Build and push images

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh qa all
```

## 9. Deploy the environment

Full rollout:

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh qa
```

Or step-by-step:

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh qa
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh qa
bash deploy/scripts/gcp/05_deploy_workers.sh qa
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh qa
bash deploy/scripts/gcp/16_deploy_observability_vm.sh qa
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh qa
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh qa
```

## 10. Create the GitHub Actions identity

```bash
bash deploy/scripts/gcp/07_bootstrap_github_actions_identity.sh qa
```

## 11. Inventory the environment

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh qa
```

## 12. Verify the key outputs

Check these:

- API Cloud Run URL
- frontend Cloud Run URL
- Flower access and auth
- worker pools exist
- vector gateway and origin are deployed
- raster gateway and origin are deployed
- labels show `env=qa`
- runtime service account name and description include the new environment

## Recommended sizing approach for a new environment

- Start from `preprod` values unless the environment is true production or needs dedicated-network rehearsal.
- Only increase `RUN_MAX_INSTANCES`, worker pool CPU/memory, and tile service max instances after real load proves it is needed.
- Keep `min-instances=0` wherever cold starts are acceptable.
