# GCP Environment Scripts

These scripts are the new deployment baseline under `deploy/`. They do not modify the original `scripts/gcp` tree.

## Main scripts

- `01_bootstrap_gcp.sh`: VPC-aware bootstrap for Cloud SQL, Memorystore, Artifact Registry, bucket, service accounts, and secrets.
- `02_sync_secret_env_files.sh`: uploads `app.env`, `worker.env`, `web.env.production`, and secret seed values from the selected environment folder.
- `03_build_and_push_images.sh`: builds backend, frontend, vector, and raster images.
- `04_deploy_cloud_run_api.sh`: deploys FastAPI to Cloud Run with Cloud SQL, Memorystore, and `GCS_BUCKET` injection.
- `05_deploy_workers.sh`: deploys either worker pools or the VM fallback.
- `08_deploy_frontend_cloud_run.sh`: deploys the React/Vite frontend from `../GriidAi-Frontend`.
- `11_deploy_flower_cloud_run.sh`: deploys Flower on Cloud Run with Secret Manager-backed basic auth.
- `12_deploy_vector_tiles_cloud_run.sh`: deploys vector tile origin and gateway on Cloud Run.
- `13_deploy_raster_tiles_cloud_run.sh`: deploys raster tile origin and gateway on Cloud Run with scale-to-zero defaults.
- `15_deploy_global_edge.sh`: creates the optional global HTTPS load balancer layer for web and API, with Cloud CDN on the frontend path.
- `16_deploy_observability_vm.sh`: creates or updates the private preprod observability VM that runs Grafana, while Managed Service for Prometheus collectors run on Cloud Run.
- `17_build_and_deploy_cloud_run_jobs.sh`: builds the `griidai-runner:latest` style Cloud Run jobs image in the environment's Artifact Registry repo, then creates the Cloud Run Job templates for the dynamic runner tiers.
- `14_deploy_environment.sh`: one-command orchestration for a full environment rollout.

## Example

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh prod
```

Every script in this folder accepts any of these config selectors:

- a config path such as `deploy/env/prod/config.env`
- an environment directory such as `deploy/env/preprod`
- an environment name such as `prod`, `preprod`, or `dev`

The shared loader also validates the intended project split and VPC guardrails from the selected environment config, so `dev` stays on `griidai-dev`, `preprod` stays on `griidai-pre-prod`, and `prod` stays on `griidai-prod`.

The Cloud Run jobs script also reads runner-specific values from `config.env`, so each environment can control its own runner image name, job prefix, canonical app environment, timeout, and VPC egress without hardcoding production paths.
