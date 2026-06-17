# GCP Production Cleanup Guide

## Purpose

This guide removes only the GriidAi production resources created by the deployment scripts.

It does not:

- disable Google Cloud APIs
- touch the default VPC
- delete unrelated VMs, databases, secrets, or repositories in the same project
- discover and delete extra resources that were added manually after deployment

## Resource inventory

The deployment scripts create two categories of production resources.

### Resources inside or directly attached to `griidai-vpc`

| Type | Config variable | Example |
| --- | --- | --- |
| Custom VPC | `NETWORK` | `griidai-vpc` |
| Private subnet | `SUBNET` | `griidai-private-subnet` |
| Cloud Router | `NAT_ROUTER_NAME` | `griidai-vpc-router` |
| Cloud NAT | `NAT_NAME` | `griidai-vpc-nat` |
| IAP SSH firewall rule | `WORKER_NETWORK_TAG` | `griidai-worker-allow-iap-ssh` |
| Service Networking private range | `SQL_PRIVATE_RANGE_NAME` | `griidai-sql-range` |
| Service Networking peering | derived from `NETWORK` | `servicenetworking.googleapis.com` peering |
| Memorystore Redis | `MEMORYSTORE_INSTANCE` | `griidai-redis` |
| Cloud SQL PostgreSQL with private IP | `SQL_INSTANCE_NAME` | `griidai-postgres` |
| Worker VM | `WORKER_VM_NAME` | `griidai-workers-1` |
| Celery light worker pool | `CELERY_LIGHT_WORKER_POOL_NAME` | `griidai-celery-light` |
| Celery heavy worker pool | `CELERY_HEAVY_WORKER_POOL_NAME` | `griidai-celery-heavy` |
| Celery beat worker pool | `CELERY_BEAT_WORKER_POOL_NAME` | `griidai-celery-beat` |
| API Cloud Run service with VPC egress | `RUN_SERVICE_NAME` | `griidai-api` |
| Flower Cloud Run service with VPC egress | `FLOWER_SERVICE_NAME` | `griidai-flower` |

### Supporting production resources in the same project

| Type | Config variable | Example |
| --- | --- | --- |
| Frontend Cloud Run service | `WEB_SERVICE_NAME` | `griidai-web` |
| Artifact Registry repository | `ARTIFACT_REPO` | `griidai-images` |
| Runtime service account | `RUNTIME_SA_NAME` | `griidai-runtime` |
| GitHub deployer service account | `DEPLOYER_SA_NAME` | `griidai-github-deployer` |
| Workload Identity pool | `WIF_POOL_ID` | `github-actions-pool` |
| Workload Identity provider | `WIF_PROVIDER_ID` | `github-actions-provider` |
| App runtime secret | `APP_ENV_SECRET` | `griidai-app-env-prod` |
| Worker runtime secret | `WORKER_ENV_SECRET` | `griidai-worker-env-prod` |
| Frontend build secret | `WEB_BUILD_ENV_SECRET` | `griidai-web-build-env-prod` |
| PostgreSQL password secret | `SQL_DB_PASSWORD_SECRET` | `griidai-postgres-password-prod` |

## Scripts added for cleanup

### Inventory script

Use this to confirm what currently exists before deleting anything:

```bash
bash scripts/gcp/09_inventory_production_resources.sh scripts/gcp/config.env
```

### Cleanup script

Dry run:

```bash
bash scripts/gcp/10_cleanup_production_resources.sh scripts/gcp/config.env
```

Execute cleanup:

```bash
bash scripts/gcp/10_cleanup_production_resources.sh scripts/gcp/config.env --execute
```

## Cleanup order

The cleanup script deletes resources in this order:

1. frontend Cloud Run service
2. API Cloud Run service
3. Flower Cloud Run service
4. worker VM
5. Celery worker pools
6. Memorystore instance
7. Cloud SQL instance
8. Service Networking peering
9. private service range
10. Cloud NAT
11. Cloud Router
12. IAP SSH firewall rule
13. subnet
14. VPC
15. Artifact Registry repository
16. runtime and deployer IAM bindings
17. Workload Identity provider and pool
18. runtime and deployer service accounts
19. Secret Manager secrets

This order matters because VPC-scoped resources block network deletion if they still exist.

The cleanup script targets the production resource names from `scripts/gcp/config.env`. If additional manual resources were added into `griidai-vpc`, delete those separately before removing the subnet and VPC.

## Exact operator flow

From the deployment repo:

```bash
cd /Users/prem/Documents/code_codex/GriidAi/prod_deployment
```

Load your deployment config:

```bash
set -a
source scripts/gcp/config.env
set +a
```

Review the inventory:

```bash
bash scripts/gcp/09_inventory_production_resources.sh scripts/gcp/config.env
```

Run the cleanup:

```bash
bash scripts/gcp/10_cleanup_production_resources.sh scripts/gcp/config.env --execute
```

Verify that the VPC-scoped resources are gone:

```bash
gcloud compute networks describe "$NETWORK"
```

```bash
gcloud redis instances describe "$MEMORYSTORE_INSTANCE" --region "$REGION"
```

```bash
gcloud sql instances describe "$SQL_INSTANCE_NAME"
```

```bash
gcloud compute instances describe "$WORKER_VM_NAME" --zone "$ZONE"
```

```bash
gcloud beta run worker-pools describe "$CELERY_LIGHT_WORKER_POOL_NAME" --region "$REGION"
```

```bash
gcloud run services describe "$FLOWER_SERVICE_NAME" --region "$REGION"
```

If those commands return not found errors, the production runtime resources have been removed.

## Important notes

- Deleting the Cloud SQL instance permanently removes the production PostgreSQL database.
- Deleting the Secret Manager secrets removes the env files and DB password stored by the deployment flow.
- Deleting the Artifact Registry repo removes all built images in that repository.
- The script intentionally leaves enabled APIs as-is. API enablement is project-level setup, not runtime state.
