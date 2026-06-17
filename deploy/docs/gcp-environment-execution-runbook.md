# GCP Environment Execution Runbook

## 1. Pick the environment

Use one of:

- `deploy/env/prod/config.env`
- `deploy/env/preprod/config.env`
- `deploy/env/dev/config.env`
- `prod`
- `preprod`
- `dev`

Current project split:

- `preprod` -> `griidai-pre-prod`
- `dev` -> `griidai-dev`
- `prod` -> `griidai-prod`

Current network split:

- `preprod` -> dedicated custom private VPC in `griidai-pre-prod`
- `dev` -> dedicated custom private VPC in `griidai-dev`
- `prod` -> dedicated custom private VPC in `griidai-prod`

If you are creating a brand new environment, follow:

- `deploy/docs/gcp-create-new-environment.md`

## 2. Fill the environment files

Update these files in the selected folder:

- `app.env`
- `worker.env`
- `web.env.production`
- `secret-values.env`

If observability is enabled for the environment, also update:

- `prometheus.env`
- `grafana.env`

Tile-service settings are now managed separately in:

- `deploy/env/common/vectortiles.<environment>.env`
- `deploy/env/common/rastertiles.<environment>.env`

Do not put Cloud SQL host, Redis host, or `GCS_BUCKET` into those files. The deploy scripts inject those from discovered GCP resources.

Each environment uses one shared runtime service account for all runtime services and one separate deployer service account for GitHub Actions.

## 3. Bootstrap the environment

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh prod
```

## 4. Upload env files and secret values

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh prod
```

## 5. Build and push all images

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh prod all
```

## 6. Deploy the runtime

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh prod
bash deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh prod
bash deploy/scripts/gcp/15_deploy_global_edge.sh prod
bash deploy/scripts/gcp/05_deploy_workers.sh prod
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh prod
bash deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh prod
bash deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh prod
```

Do not run `16_deploy_observability_vm.sh` for production in the current rollout plan.
`prod` intentionally keeps `OBSERVABILITY_ENABLED=false` for now.

When `GLOBAL_EDGE_ENABLED=true`, create or update the required DNS `A` records after `15_deploy_global_edge.sh` prints the global IPs.

## 7. Or run the full rollout

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh prod
```

## 8. Inventory the environment

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh prod
```

## 9. Filter by environment in operations and billing

Use labels to separate `prod` and `preprod` in Cloud Console and billing exports:

- `labels.env=dev`
- `labels.env=prod`
- `labels.env=preprod`

Use component labels to narrow the view further:

- `labels.component=api`
- `labels.component=cloudsql`
- `labels.component=rastertiles-gateway`

## 10. Production scale guidance

For the current production profile and the scale-up path for global traffic, use:

- `deploy/docs/gcp-production-global-scale-guide.md`

For production billing report setup in Cloud Console, use:

- `deploy/docs/gcp-prod-billing-reports-runbook.md`

For Grafana dashboard design guidance for `preprod` and `prod`, use:

- `deploy/docs/gcp-grafana-environment-dashboards.md`

For the preprod Managed Service for Prometheus + Grafana rollout and access steps, use:

- `deploy/docs/gcp-preprod-observability-runbook.md`

For the full preprod deployment sequence, use:

- `deploy/docs/gcp-preprod-deployment-runbook.md`

For the project migration and first rollout of the new dedicated preprod project, use:

- `deploy/docs/gcp-preprod-project-migration-runbook.md`

For the low-cost dedicated development environment rollout, use:

- `deploy/docs/gcp-dev-deployment-runbook.md`
