# GCP Module Communication And Environment Variable Reference

## Purpose

This document explains:

- which modules communicate with which other modules
- which environment variables enable that communication
- which variables are user-managed secrets versus deployment-injected infrastructure values
- which variables are public-facing, admin-only, or private internal

This document is intentionally narrower than the main deployment strategy. It focuses on runtime communication only.

## Inter-Communication Diagram

```mermaid
flowchart TB
    Browser["Browser / End User"]

    subgraph PublicServices["Public Services"]
      Web["Frontend Cloud Run"]
      API["FastAPI Cloud Run"]
    end

    subgraph AdminServices["Admin Services"]
      Flower["Flower Cloud Run"]
    end

    subgraph PrivateServices["Private Runtime Services"]
      Redis[("Memorystore Redis")]
      Postgres[("Cloud SQL PostgreSQL")]
      Light["celery-light"]
      Heavy["celery-heavy"]
      Beat["celery-beat"]
    end

    Browser -->|"HTTPS using VITE_API_BASE_URL"| Web
    Web -->|"HTTPS API calls"| API
    API -->|"POSTGRES_URL or POSTGRES_*"| Postgres
    API -->|"CELERY_BROKER_URL / CELERY_RESULT_BACKEND"| Redis
    Beat -->|"CELERY_BROKER_URL"| Redis
    Redis -->|"light queue"| Light
    Redis -->|"heavy queue"| Heavy
    Light -->|"POSTGRES_URL or POSTGRES_*"| Postgres
    Heavy -->|"POSTGRES_URL or POSTGRES_*"| Postgres
    Flower -->|"CELERY_BROKER_URL / CELERY_RESULT_BACKEND"| Redis
```

## Runtime Variable Flow

```mermaid
flowchart LR
    SecretApp["APP_ENV_SECRET"]
    SecretWorker["WORKER_ENV_SECRET"]
    SecretWeb["WEB_BUILD_ENV_SECRET"]
    DeployAPI["04_deploy_cloud_run_api.sh"]
    DeployWorkersVM["05_deploy_workers_vm.sh"]
    DeployWorkersPools["05_deploy_workers_worker_pools.sh"]
    DeployFlower["11_deploy_flower_cloud_run.sh"]
    BuildWeb["03_build_and_push_images.sh"]

    SecretApp --> DeployAPI
    SecretWorker --> DeployWorkersVM
    SecretWorker --> DeployWorkersPools
    SecretWorker --> DeployFlower
    SecretWeb --> BuildWeb

    DeployAPI --> APIEnv["FastAPI runtime env"]
    DeployWorkersVM --> WorkerEnv["VM worker runtime env"]
    DeployWorkersPools --> PoolEnv["Worker pool runtime env"]
    DeployFlower --> FlowerEnv["Flower runtime env"]
    BuildWeb --> WebEnv["Frontend build env"]

    DerivedRedis["Derived: REDIS_HOST REDIS_PORT CELERY_BROKER_URL CELERY_RESULT_BACKEND"] --> APIEnv
    DerivedRedis --> WorkerEnv
    DerivedRedis --> PoolEnv
    DerivedRedis --> FlowerEnv

    DerivedPG["Derived: POSTGRES_HOST POSTGRES_PORT POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD POSTGRES_URL SQL_INSTANCE_CONNECTION_NAME"] --> APIEnv
    DerivedPG --> WorkerEnv
    DerivedPG --> PoolEnv

    DerivedWeb["Derived: VITE_API_BASE_URL"] --> WebEnv
```

## Variable Classification

| Category | Meaning |
| --- | --- |
| User-managed runtime variable | You store and maintain it in `app.env`, `worker.env`, or frontend build env |
| Deployment-injected variable | The GCP deployment scripts discover and inject it automatically |
| Public client variable | Ends up in the frontend bundle and is visible to browser clients |
| Private runtime variable | Used only inside Cloud Run, worker pools, or the worker VM |

## Frontend Module

### Communication purpose

The frontend communicates outward to the FastAPI API over HTTPS.

### Variables

| Variable | Source | Category | Used for |
| --- | --- | --- | --- |
| `VITE_API_BASE_URL` | injected by [03_build_and_push_images.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/03_build_and_push_images.sh) from `FRONTEND_API_BASE_URL` | Public client variable | Browser-side base URL for FastAPI |
| other `VITE_*` variables | `WEB_BUILD_ENV_SECRET` | Public client variable | Any other frontend-to-external-service configuration |

### Notes

- `VITE_API_BASE_URL` is the main module-to-module communication variable for the frontend.
- Any `VITE_*` variable is public after build time and should never contain secrets.

## FastAPI Module

### Communication purpose

FastAPI communicates with:

- Cloud SQL PostgreSQL
- Memorystore Redis as Celery broker and result backend
- browser clients and frontend clients over HTTPS

### Variables

| Variable | Source | Category | Used for |
| --- | --- | --- | --- |
| `POSTGRES_HOST` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | PostgreSQL hostname or private IP |
| `POSTGRES_PORT` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | PostgreSQL port |
| `POSTGRES_DB` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | PostgreSQL database name |
| `POSTGRES_USER` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | PostgreSQL username |
| `POSTGRES_PASSWORD` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | PostgreSQL password |
| `POSTGRES_URL` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Full PostgreSQL connection string |
| `SQL_INSTANCE_CONNECTION_NAME` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Cloud SQL instance identifier for connector-aware libraries |
| `REDIS_HOST` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Redis host |
| `REDIS_PORT` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Redis port |
| `CELERY_BROKER_URL` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Broker URL used to publish Celery tasks |
| `CELERY_RESULT_BACKEND` | injected by [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | Private runtime variable | Result backend used to read task state/results |
| `FRONTEND_URL` | user-managed in [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) | User-managed runtime variable | API-side reference to the frontend origin |
| `ALLOWED_ORIGINS` | user-managed in [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) | User-managed runtime variable | CORS allow-list for frontend/browser access |
| `API_BASE_URL` | user-managed in [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) | User-managed runtime variable | Self-reference or URL generation inside the API |
| `INTERNAL_TASK_UPDATE_TOKEN` | user-managed in [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) | User-managed runtime variable | Optional token for trusted internal task callback flows |

### Notes

- `POSTGRES_URL` is the cleanest single variable for API-to-database communication.
- `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` are the main API-to-worker communication variables.
- The older `REDIS_URL` value in [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) is not the variable injected by the GCP deployment scripts; the deployment path standardizes on `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND`.

## Celery Worker Modules

### Communication purpose

`celery-light`, `celery-heavy`, and `celery-beat` communicate with:

- Memorystore Redis
- Cloud SQL PostgreSQL
- optionally the FastAPI API if task code calls API endpoints using `API_BASE_URL`

### Variables

| Variable | Source | Category | Used for |
| --- | --- | --- | --- |
| `CELERY_BROKER_URL` | injected by [05_deploy_workers_vm.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_vm.sh) or [05_deploy_workers_worker_pools.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_worker_pools.sh) | Private runtime variable | Redis broker for task consumption and beat publishing |
| `CELERY_RESULT_BACKEND` | injected by worker deployment scripts | Private runtime variable | Redis result backend |
| `REDIS_HOST` | injected by worker deployment scripts | Private runtime variable | Redis host |
| `REDIS_PORT` | injected by worker deployment scripts | Private runtime variable | Redis port |
| `POSTGRES_HOST` | injected by worker deployment scripts | Private runtime variable | PostgreSQL private IP |
| `POSTGRES_PORT` | injected by worker deployment scripts | Private runtime variable | PostgreSQL port |
| `POSTGRES_DB` | injected by worker deployment scripts | Private runtime variable | PostgreSQL database name |
| `POSTGRES_USER` | injected by worker deployment scripts | Private runtime variable | PostgreSQL username |
| `POSTGRES_PASSWORD` | injected by worker deployment scripts | Private runtime variable | PostgreSQL password |
| `POSTGRES_URL` | injected by worker deployment scripts | Private runtime variable | Full PostgreSQL connection string |
| `SQL_INSTANCE_CONNECTION_NAME` | injected by worker deployment scripts | Private runtime variable | Cloud SQL instance identifier |
| `CELERY_LIGHT_CONCURRENCY` | injected by [05_deploy_workers_vm.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_vm.sh) and read by [docker-compose.workers.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docker-compose.workers.yml) or the worker-pool deploy script | User-managed deployment variable | Runtime concurrency for light workers |
| `CELERY_HEAVY_CONCURRENCY` | injected by worker deployment scripts | User-managed deployment variable | Runtime concurrency for heavy workers |
| `API_BASE_URL` | user-managed in [worker.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/worker.env) | User-managed runtime variable | Worker-to-API communication if tasks call FastAPI |
| `INTERNAL_TASK_UPDATE_TOKEN` | user-managed in [worker.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/worker.env) | User-managed runtime variable | Trusted internal callbacks or status updates |

### Notes

- `celery-beat` mainly needs `CELERY_BROKER_URL`.
- `celery-light` and `celery-heavy` normally need both Redis and PostgreSQL variables.
- The VM runtime and worker-pool runtime receive the same communication variables; only the execution environment changes.

## Flower Module

### Communication purpose

Flower communicates primarily with Redis to inspect queue and worker state. It is an admin module, not part of the end-user request path.

### Variables

| Variable | Source | Category | Used for |
| --- | --- | --- | --- |
| `CELERY_BROKER_URL` | injected by [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) | Private runtime variable | Connect Flower to the Celery broker |
| `CELERY_RESULT_BACKEND` | injected by [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) | Private runtime variable | Read task result metadata if used |
| `REDIS_HOST` | injected by [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) | Private runtime variable | Redis host |
| `REDIS_PORT` | injected by [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) | Private runtime variable | Redis port |
| `FLOWER_BASIC_AUTH` | injected by [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) from config | Restricted admin variable | Flower login protection |
| `FLOWER_INGRESS` | deployment config in [config.env.example](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/config.env.example) | Deployment setting | Network exposure policy for Flower |
| `FLOWER_ALLOW_UNAUTHENTICATED` | deployment config in [config.env.example](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/config.env.example) | Deployment setting | Whether Flower is public or IAM-restricted |

### Notes

- Keep Flower authenticated and admin-only.
- Flower should not be treated as a public application endpoint.

## FastAPI To PostgreSQL Communication Variables

These are the minimum variables that enable the API to connect to PostgreSQL:

| Variable | Required |
| --- | --- |
| `POSTGRES_HOST` | Yes |
| `POSTGRES_PORT` | Yes |
| `POSTGRES_DB` | Yes |
| `POSTGRES_USER` | Yes |
| `POSTGRES_PASSWORD` | Yes |
| `POSTGRES_URL` | Recommended canonical form |

## FastAPI To Celery / Redis Communication Variables

These are the minimum variables that enable the API to publish tasks and read task state:

| Variable | Required |
| --- | --- |
| `CELERY_BROKER_URL` | Yes |
| `CELERY_RESULT_BACKEND` | Yes |
| `REDIS_HOST` | Optional helper |
| `REDIS_PORT` | Optional helper |

## Worker To PostgreSQL Communication Variables

These are the minimum variables that enable Celery workers to persist task output:

| Variable | Required |
| --- | --- |
| `POSTGRES_HOST` | Yes |
| `POSTGRES_PORT` | Yes |
| `POSTGRES_DB` | Yes |
| `POSTGRES_USER` | Yes |
| `POSTGRES_PASSWORD` | Yes |
| `POSTGRES_URL` | Recommended canonical form |

## Worker To Redis Communication Variables

These are the minimum variables that enable workers and beat to communicate with the queue:

| Variable | Required |
| --- | --- |
| `CELERY_BROKER_URL` | Yes |
| `CELERY_RESULT_BACKEND` | Usually yes |
| `REDIS_HOST` | Optional helper |
| `REDIS_PORT` | Optional helper |

## Deployment Script Ownership Of Communication Variables

| Deployment script | Variables it injects for communication |
| --- | --- |
| [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh) | `REDIS_HOST`, `REDIS_PORT`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_URL`, `SQL_INSTANCE_CONNECTION_NAME` |
| [05_deploy_workers_vm.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_vm.sh) | `REDIS_HOST`, `REDIS_PORT`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_URL`, `SQL_INSTANCE_CONNECTION_NAME`, worker concurrency variables |
| [05_deploy_workers_worker_pools.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_worker_pools.sh) | same Redis and PostgreSQL variables as VM workers |
| [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh) | `REDIS_HOST`, `REDIS_PORT`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `FLOWER_BASIC_AUTH` |
| [03_build_and_push_images.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/03_build_and_push_images.sh) | `VITE_API_BASE_URL` appended into frontend build env |

## Recommended Cleanup In Source Env Files

To reduce confusion in production:

- prefer `POSTGRES_URL` plus its component variables as injected by deploy scripts
- prefer `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` over old local `REDIS_URL` assumptions
- keep `VITE_API_BASE_URL` as the single frontend-to-API communication variable

If you want, the next cleanup pass can normalize [app.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/app.env) and [worker.env](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/worker.env) so the local files match the production deployment contract more closely.
