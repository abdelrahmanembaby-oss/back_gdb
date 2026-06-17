# Preprod Project Migration Runbook

## Goal

Move the `preprod` environment from the legacy `assetrx-slr` project into the
new dedicated `griidai-pre-prod` project, validate the replicated environment,
and only then retire the older preprod resources.

This runbook assumes:

- the new GCP project `griidai-pre-prod` already exists
- the checked-in `preprod` config is now the source of truth for the new project
- you will keep the old preprod in `assetrx-slr` alive until validation is done

Run all commands from the backend repository root.

## Target architecture

The current checked-in `preprod` profile now deploys:

- project: `griidai-pre-prod`
- region: `us-east1`
- dedicated custom VPC: `griidai-preprod-vpc`
- dedicated subnet: `griidai-preprod-private-subnet`
- Cloud Run API, web, Flower, vector tiles, and raster tiles
- Cloud Run worker pools for Celery `light`, `heavy`, and `beat`
- private Cloud SQL and Memorystore
- Managed Service for Prometheus on API and Flower
- private Grafana VM for observability

## Source of truth files

Review and update these files before the first deployment:

- `deploy/env/preprod/config.env`
- `deploy/env/preprod/app.env`
- `deploy/env/preprod/worker.env`
- `deploy/env/preprod/web.env.production`
- `deploy/env/preprod/secret-values.env`
- `deploy/env/preprod/prometheus.env`
- `deploy/env/preprod/grafana.env`
- `deploy/env/common/vectortiles.preprod.env`
- `deploy/env/common/rastertiles.preprod.env`

The `preprod` selector now resolves to:

```bash
deploy/env/preprod/config.env
```

and that config now enforces:

```bash
PROJECT_ID="griidai-pre-prod"
EXPECTED_PROJECT_ID="griidai-pre-prod"
```

## 1. Review the main environment settings

Open `deploy/env/preprod/config.env` and confirm at least these values:

```bash
ENVIRONMENT="preprod"
PROJECT_ID="griidai-pre-prod"
EXPECTED_PROJECT_ID="griidai-pre-prod"
REGION="us-east1"
ZONE="us-east1-b"

USE_CUSTOM_VPC="true"
NETWORK="${RESOURCE_PREFIX}-vpc"
SUBNET="${RESOURCE_PREFIX}-private-subnet"
SUBNET_CIDR="10.21.0.0/24"
NAT_ROUTER_NAME="${RESOURCE_PREFIX}-router"
NAT_NAME="${RESOURCE_PREFIX}-nat"
SQL_PRIVATE_RANGE_NAME="${RESOURCE_PREFIX}-sql-range"
```

Also review:

- service sizing for API, web, Flower, and worker pools
- `GLOBAL_EDGE_ENABLED`, which is still `false` by default for preprod
- `OBSERVABILITY_ENABLED`, which is `true` in the current preprod profile

## 2. Review runtime env files

### `deploy/env/preprod/app.env`

Check:

- OAuth callback and redirect URLs
- allowed frontend origin values
- third-party API keys
- any environment-specific flags such as `APP_ENV`, Langfuse, tiles, and auth mode

Do not add:

- `POSTGRES_HOST`
- `POSTGRES_URL`
- `REDIS_URL`
- `CELERY_BROKER_URL`
- `CELERY_RESULT_BACKEND`
- `GCS_BUCKET`

Those are injected by the deploy scripts.

### `deploy/env/preprod/worker.env`

Check:

- Celery settings
- third-party keys
- environment labels
- any Batch / Cloud Run job settings you rely on

### `deploy/env/preprod/web.env.production`

Check:

- `VITE_API_BASE_URL`
- `VITE_APP_ENV`
- any frontend-only public config values

If you plan to use the dedicated preprod domains, the API URL should point to
the preprod API hostname rather than production.

### `deploy/env/preprod/secret-values.env`

Check:

- Cloud SQL password seed
- Flower basic auth
- internal task update token
- vector and raster API key seeds
- Prometheus and Grafana admin password seed values

Quote values that contain shell-special characters such as `&`, spaces, or `:`.

## 3. Review tile-service env files

Update:

- `deploy/env/common/vectortiles.preprod.env`
- `deploy/env/common/rastertiles.preprod.env`

Check:

- allowed origins / referers
- public tile hostnames
- storage prefixes
- scaling limits

## 4. Bootstrap the new preprod project

Run:

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh preprod
```

This step creates or updates the shared preprod foundation in `griidai-pre-prod`:

- custom VPC, subnet, router, NAT, and private services access
- Cloud SQL with private IP
- Memorystore with private IP
- Artifact Registry repository
- deployment bucket
- runtime and deployer service accounts
- Secret Manager placeholders
- IAM bindings required by the deploy stack

If the script aborts on a project guardrail, it means the selected config no
longer matches `griidai-pre-prod`.

## 5. Sync env files and secret seed values

Run:

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh preprod
```

This uploads the checked-in `preprod` env files and seeded secret values to
Secret Manager in `griidai-pre-prod`.

## 6. Build and push the preprod images

For a full first rollout:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh preprod all
```

This writes the resolved deploy tag into:

```bash
deploy/env/preprod/.last_build.env
```

That file is later reused by the deploy scripts so API, workers, web, Flower,
and tile services stay aligned to the same image set.

## 7. Deploy the runtime services

Deploy in this order:

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh preprod
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh preprod
bash deploy/scripts/gcp/05_deploy_workers.sh preprod
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh preprod
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh preprod
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh preprod
bash deploy/scripts/gcp/16_deploy_observability_vm.sh preprod
```

Notes:

- `15_deploy_global_edge.sh` is not required for preprod unless you explicitly
  want to rehearse the production DNS and certificate flow.
- the web deploy builds the frontend from `deploy/env/preprod/web.env.production`
  before it deploys the Cloud Run service
- worker pools and Flower still depend on the synced worker env secret, so run
  step 5 before deploying them

## 8. Inventory and verify the new preprod environment

Run:

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh preprod
```

Recommended checks:

### API service

```bash
gcloud run services describe griidai-preprod-api \
  --project=griidai-pre-prod \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Web service

```bash
gcloud run services describe griidai-preprod-web \
  --project=griidai-pre-prod \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Worker pools

```bash
gcloud beta run worker-pools describe griidai-preprod-celery-light \
  --project=griidai-pre-prod \
  --region=us-east1 \
  --format='yaml(spec.template.containers,status)'
```

### Flower

```bash
gcloud run services describe griidai-preprod-flower \
  --project=griidai-pre-prod \
  --region=us-east1 \
  --format='value(status.url,status.latestReadyRevisionName)'
```

### Observability VM

```bash
gcloud compute ssh griidai-preprod-observability \
  --project=griidai-pre-prod \
  --zone=us-east1-b \
  --tunnel-through-iap \
  -- -L 3000:localhost:3000
```

### Cloud SQL

```bash
gcloud sql instances describe griidai-preprod-postgres \
  --project=griidai-pre-prod \
  --format='yaml(name,region,settings.ipConfiguration.privateNetwork,state)'
```

### Redis

```bash
gcloud redis instances describe griidai-preprod-redis \
  --project=griidai-pre-prod \
  --region=us-east1 \
  --format='yaml(name,tier,host,port,state)'
```

## 9. Recommended first full rollout shortcut

If the files are already reviewed and you want the orchestrated path after the
initial bootstrap:

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh preprod
```

## 10. Cutover validation checklist

Before retiring the old preprod in `assetrx-slr`, validate:

- API login and authenticated user flows
- background task execution across `light`, `heavy`, and `beat`
- tile-serving endpoints
- file upload and download flows
- Grafana access through the new observability VM
- any external webhooks, SMTP, OAuth, or third-party callbacks that were
  project-specific in the old environment

It is safer to keep both environments alive until this checklist is green.

## 11. Retire the old preprod in `assetrx-slr`

Do not use the `preprod` selector to clean up the old project anymore. It now
belongs to `griidai-pre-prod`.

If you want to use the cleanup scripts against the old environment, first create
a temporary legacy config copy such as:

```bash
deploy/env/preprod-assetrx/config.env
```

with:

- `PROJECT_ID="assetrx-slr"`
- the old network mode and resource names
- the old env/secret file references

Then run cleanup explicitly against that legacy config path:

```bash
bash deploy/scripts/gcp/10_cleanup_environment_resources.sh deploy/env/preprod-assetrx/config.env
```

If you prefer to retire resources manually in Cloud Console, delete them in this
order to reduce dependency conflicts:

1. Cloud Run services and worker pools
2. observability VM
3. Cloud SQL and Memorystore
4. deployment bucket contents and bucket
5. Artifact Registry repo images and repo
6. Secret Manager secrets
7. service accounts and GitHub WIF resources
8. VPC, subnet, NAT, router, and private service access

Only remove the old project-level resources after you are sure no DNS, OAuth,
or support workflow still points at `assetrx-slr`.
