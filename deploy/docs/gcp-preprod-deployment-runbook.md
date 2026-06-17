# Preprod Deployment Runbook

## Goal

Deploy the full `preprod` environment with the latest `deploy/` scripts and the current observability model:

- FastAPI on Cloud Run
- React frontend on Cloud Run
- Celery worker pools
- Flower on Cloud Run
- Managed Service for Prometheus sidecars on API and Flower
- Grafana on the private observability VM
- vector and raster tile services on Cloud Run

Project split reminder:

- `preprod` runs in `griidai-pre-prod`
- `prod` runs in `griidai-prod`

Run all commands from the backend repository root.

## Files to review before deployment

Update these preprod files first:

- `deploy/env/preprod/config.env`
- `deploy/env/preprod/app.env`
- `deploy/env/preprod/worker.env`
- `deploy/env/preprod/web.env.production`
- `deploy/env/preprod/secret-values.env`
- `deploy/env/preprod/prometheus.env`
- `deploy/env/preprod/grafana.env`
- `deploy/env/common/vectortiles.preprod.env`
- `deploy/env/common/rastertiles.preprod.env`

The checked-in preprod profile is now tuned for roughly 50+ concurrent users in
UAT rather than the earlier minimal smoke-test posture. The main sizing knobs
are in:

- `deploy/env/preprod/config.env`
- `deploy/env/common/vectortiles.preprod.env`
- `deploy/env/common/rastertiles.preprod.env`

## Recommended deploy order

### 1. Set the config file

```bash
CONFIG_FILE="deploy/env/preprod/config.env"
```

### 2. Bootstrap shared GCP resources

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh "$CONFIG_FILE"
```

This step prepares:

- dedicated preprod VPC, subnet, private-services access, and Cloud Router / NAT
- the private observability VM network path in the dedicated preprod project
- Cloud SQL
- Memorystore
- deployment bucket
- Artifact Registry
- the shared runtime service account
- Secret Manager secrets used by preprod

If you changed Cloud SQL or Memorystore sizing in `deploy/env/preprod/config.env`,
rerun this bootstrap step before redeploying runtime services so the stateful
resource profile is updated first.

### 3. Sync env files and secret seed values

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh "$CONFIG_FILE"
```

### 4. Build and push the images needed for preprod

For a full preprod rollout:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh "$CONFIG_FILE" all
```

The build script now writes a build state file at:

```bash
deploy/env/preprod/.last_build.env
```

When `IMAGE_TAG="latest"`, the build step materializes a unique deploy tag and records it in that file. All later deploy scripts automatically reuse that recorded tag, so API, workers, web, Flower, and tile services deploy the exact image set from the most recent successful build instead of reusing a mutable `latest` blindly.

For an observability-only refresh after backend metrics changes:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh "$CONFIG_FILE" api
```

What to look for in the build logs:

- `Deploy image tag for this build`: the unique tag that will be reused by deploy steps
- `Build state file to update on success`: confirms where the shared build metadata is stored
- `expected image digest`: the Artifact Registry digest that should later show up on the live revision or worker pool
- `Recorded build components`: confirms whether the run built `api`, `workers`, `web`, `tiles`, or all of them

### 5. Deploy the API

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh "$CONFIG_FILE"
```

This deploy now:

- injects Cloud SQL, Redis, bucket, and internal token runtime settings
- mounts the custom `RunMonitoring` config for the managed collector
- deploys the FastAPI app and collector as a multi-container Cloud Run service

What to look for in deploy logs:

- `Build coverage check`: warns if the current deploy is using a component that was not part of the last recorded build
- `expected image tag` and `expected image digest`: the image the service should receive
- `latest ready revision`: the Cloud Run revision that is serving traffic
- `latest ready revision image`: the real resolved image on that revision
- `deployed image check: MATCH`: the expected image and the live revision agree

### 6. Deploy Celery workers

```bash
bash deploy/scripts/gcp/05_deploy_workers.sh "$CONFIG_FILE"
```

### 7. Deploy the frontend

```bash
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh "$CONFIG_FILE"
```

### 8. Deploy Flower

```bash
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh "$CONFIG_FILE"
```

### 9. Deploy tile services

```bash
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh "$CONFIG_FILE"
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh "$CONFIG_FILE"
```

### 10. Deploy Grafana on the observability VM

```bash
bash deploy/scripts/gcp/16_deploy_observability_vm.sh "$CONFIG_FILE"
```

If you want a public preprod Grafana hostname with GoDaddy DNS and HTTPS after the VM is up, continue with:

- `deploy/docs/gcp-preprod-grafana-subdomain.md`

### 11. Inventory the environment

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh "$CONFIG_FILE"
```

## Fastest way to confirm latest code is really deployed

After build and deploy, compare three things:

1. the recorded build tag in `deploy/env/preprod/.last_build.env`
2. the expected image digest printed by the build and deploy scripts
3. the live revision or worker-pool image returned by Google Cloud

Quick checks:

```bash
cat deploy/env/preprod/.last_build.env
```

```bash
gcloud run services describe griidai-preprod-api \
  --region us-east1 \
  --format='value(status.latestReadyRevisionName,spec.template.spec.containers[0].image)'
```

```bash
gcloud run revisions describe "$(gcloud run services describe griidai-preprod-api --region us-east1 --format='value(status.latestReadyRevisionName)')" \
  --region us-east1 \
  --format='yaml(spec.containers,status.conditions)'
```

```bash
gcloud beta run worker-pools describe griidai-preprod-celery-light \
  --region us-east1 \
  --format='yaml(spec.template.containers,status,metadata.generation)'
```

If a deploy script prints `MISMATCH or unverifiable`, treat that as the first signal that the service is not running the image you just built.

## One-command rollout

If the environment files are already correct and you want the orchestrated path:

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh "$CONFIG_FILE"
```

## Validate the preprod environment

### API

```bash
gcloud run services describe griidai-preprod-api \
  --project=griidai-pre-prod \
  --region us-east1 \
  --format='value(status.url)'
```

### Flower

```bash
gcloud run services describe griidai-preprod-flower \
  --project=griidai-pre-prod \
  --region us-east1 \
  --format='value(status.url)'
```

### Grafana

```bash
gcloud compute ssh griidai-preprod-observability \
  --project=griidai-pre-prod \
  --zone us-east1-b \
  --tunnel-through-iap \
  -- -L 3000:localhost:3000
```

Then browse to `http://localhost:3000`.

## Common update paths

### Backend code changed

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh "$CONFIG_FILE" api
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh "$CONFIG_FILE"
```

### Worker code changed

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh "$CONFIG_FILE" workers
bash deploy/scripts/gcp/05_deploy_workers.sh "$CONFIG_FILE"
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh "$CONFIG_FILE"
```

### Frontend code changed

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh "$CONFIG_FILE" web
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh "$CONFIG_FILE"
```

### Observability config changed

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh "$CONFIG_FILE"
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh "$CONFIG_FILE"
bash deploy/scripts/gcp/16_deploy_observability_vm.sh "$CONFIG_FILE"
```

## Troubleshooting shortcuts

### API revision logs

```bash
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="griidai-preprod-api"' \
  --project=griidai-pre-prod \
  --freshness=30m \
  --limit=100
```

Look for:

- the `revision_name` printed by the deploy script
- app startup messages that clearly belong to the new code path
- absence of old warnings or removed code paths you expected to disappear

### Flower revision logs

```bash
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="griidai-preprod-flower"' \
  --project=griidai-pre-prod \
  --freshness=30m \
  --limit=100
```

Look for:

- the latest ready revision printed by the Flower deploy script
- the image match line in the deploy output
- expected startup messages from the new Flower image

### Grafana container logs on the VM

```bash
gcloud compute ssh griidai-preprod-observability \
  --project=griidai-pre-prod \
  --zone us-east1-b \
  --tunnel-through-iap \
  --command "sudo docker logs griidai-grafana --tail 200"
```
