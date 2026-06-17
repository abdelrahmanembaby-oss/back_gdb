# GCP Scripts

## Files

- `config.env.example`: sample deployment configuration.
- `_common.sh`: shared helpers.
- `01_bootstrap_gcp.sh`: creates the dedicated VPC, Memorystore, Cloud SQL, secrets, IAM, and base infra.
- `02_sync_secret_env_files.sh`: uploads app, worker, and optional frontend build env files to Secret Manager.
- `03_build_and_push_images.sh`: builds and pushes API, Celery, Flower, and frontend images.
- `04_deploy_cloud_run_api.sh`: deploys FastAPI to Cloud Run with Redis and Cloud SQL env injection.
- `05_deploy_workers.sh`: selects the worker runtime and deploys either VM-based workers or Cloud Run worker pools.
- `05_deploy_workers_vm.sh`: deploys Celery workers and beat on a private VM.
- `05_deploy_workers_worker_pools.sh`: deploys Celery workers and beat on Cloud Run worker pools.
- `06_scale_workers.sh`: scales light and heavy Celery workers on the selected runtime.
- `07_bootstrap_github_actions_identity.sh`: creates Workload Identity Federation and the deployer service account.
- `08_deploy_frontend_cloud_run.sh`: deploys the frontend image to Cloud Run.
- `11_deploy_flower_cloud_run.sh`: deploys Flower as a separate Cloud Run service.
- `09_inventory_production_resources.sh`: shows the production resources created by the deployment scripts.
- `10_cleanup_production_resources.sh`: deletes the production resources created by the deployment scripts.
- `worker_vm_setup.sh`: worker VM bootstrap helper.

Cloud Run services in these scripts use `--network` and `--subnet` to attach outbound traffic to `griidai-vpc`. Keep public entry services public with appropriate ingress, and reserve restricted ingress for admin or internal-only services.

## Quick start

```bash
cp scripts/gcp/config.env.example scripts/gcp/config.env

bash scripts/gcp/01_bootstrap_gcp.sh scripts/gcp/config.env
bash scripts/gcp/02_sync_secret_env_files.sh scripts/gcp/config.env ./app.env ./worker.env ./web.env.production
bash scripts/gcp/03_build_and_push_images.sh scripts/gcp/config.env all
bash scripts/gcp/04_deploy_cloud_run_api.sh scripts/gcp/config.env
bash scripts/gcp/08_deploy_frontend_cloud_run.sh scripts/gcp/config.env
bash scripts/gcp/05_deploy_workers.sh scripts/gcp/config.env
bash scripts/gcp/11_deploy_flower_cloud_run.sh scripts/gcp/config.env
bash scripts/gcp/07_bootstrap_github_actions_identity.sh scripts/gcp/config.env
```

## Cleanup

```bash
bash scripts/gcp/09_inventory_production_resources.sh scripts/gcp/config.env
bash scripts/gcp/10_cleanup_production_resources.sh scripts/gcp/config.env --execute
```

## Documents

- [gcp-production-deployment-strategy.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-production-deployment-strategy.md)
- [gcp-deployment-execution-guide.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-deployment-execution-guide.md)
- [gcp-worker-runtime-evaluation.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-worker-runtime-evaluation.md)
- [gcp-production-cleanup-guide.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-production-cleanup-guide.md)
- [templates-deploy-frontend-repo.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/templates-deploy-frontend-repo.yml)
