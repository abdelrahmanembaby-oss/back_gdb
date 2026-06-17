# GCP Production Deployment Strategy

## Summary

This production setup is designed for a 100+ user workload with low operational overhead and a clean path to scale later without introducing Kubernetes.

The recommended deployment model is:

- `GriidAi-Frontend` React/Vite app on Cloud Run as a public web service.
- `app` FastAPI service on Cloud Run as a public API service.
- `celery-light`, `celery-heavy`, and `celery-beat` on one private Compute Engine VM by default.
- `flower` on a separate authenticated Cloud Run service.
- optional Cloud Run worker pools for Celery after worker local-disk dependencies are externalized.
- Google Cloud Memorystore for Redis instead of a Redis container.
- Google Cloud SQL for PostgreSQL with private IP inside the same dedicated VPC.
- Secret Manager for runtime env files and the database password.
- Artifact Registry for all container images.

This gives you:

- public web and API endpoints with autoscaling
- private data services inside a dedicated VPC
- simple operations now
- enough structure to scale up later

## Dedicated network design

The production deployment uses a dedicated custom VPC and does not depend on the default VPC.

- Cloud SQL private IP lives in the dedicated VPC.
- Memorystore private IP lives in the same VPC.
- The worker VM is private-only and has no external IP.
- SSH access to the worker VM uses IAP tunneling.
- The subnet is configured with Private Google Access and VPC Flow Logs.
- Cloud NAT provides controlled outbound internet access for the private worker VM so it can install packages and pull artifacts without an external IP.
- No default-VPC peering is part of the design.

Cloud Run itself is a managed service outside your VPC. In this deployment, the Cloud Run services that need private backends attach to `griidai-vpc` for outbound traffic so they can reach Cloud SQL, Memorystore, and internal-only services privately.

## Architecture

```mermaid
flowchart TB
    Internet["Public Internet"]
    Users["Users"]
    Admin["Admin Operators"]

    subgraph PublicEdge["Publicly Exposed Cloud Run Services"]
      Web["Frontend Web Cloud Run"]
      API["FastAPI Cloud Run"]
    end

    subgraph AdminEdge["Restricted Admin Surface"]
      Flower["Flower Cloud Run"]
    end

    subgraph PrivateNet["Dedicated Private VPC griidai-vpc"]
      Redis[("Memorystore Redis")]
      Postgres[("Cloud SQL PostgreSQL private IP")]
      WorkerVM["Worker VM default runtime"]
      WorkerPools["Optional Cloud Run worker pools"]
      Light["celery-light"]
      Heavy["celery-heavy"]
      Beat["celery-beat"]
      NAT["Cloud NAT"]
    end

    subgraph Delivery["CI CD and Secret Delivery"]
      BackendRepo["Backend repo"]
      FrontendRepo["Frontend repo"]
      GHABackend["GitHub Actions backend"]
      GHAFrontend["GitHub Actions frontend"]
      AR["Artifact Registry"]
      SM["Secret Manager"]
    end

    Users --> Internet
    Internet --> Web
    Internet --> API
    Admin -->|"HTTPS with IAM auth"| Flower

    Web -->|"HTTPS API calls"| API
    API -->|"SQL read/write"| Postgres
    API -->|"Celery task publish"| Redis

    Beat -->|"scheduled task publish"| Redis
    Redis -->|"light queue"| Light
    Redis -->|"heavy queue"| Heavy
    Light -->|"task state and results"| Postgres
    Heavy -->|"task state and results"| Postgres
    Flower -->|"broker inspection and worker monitoring"| Redis

    WorkerVM --> Light
    WorkerVM --> Heavy
    WorkerVM --> Beat

    WorkerPools --> Light
    WorkerPools --> Heavy
    WorkerPools --> Beat

    WorkerVM -->|"outbound package pulls only"| NAT

    BackendRepo --> GHABackend
    FrontendRepo --> GHAFrontend
    GHABackend --> AR
    GHAFrontend --> AR
    GHABackend --> SM
    GHAFrontend --> SM
    AR --> API
    AR --> Web
    AR --> WorkerVM
    AR --> WorkerPools
    AR --> Flower
    SM --> API
    SM --> WorkerVM
    SM --> WorkerPools
    SM --> Flower
```

## Public And Private Exposure

```mermaid
flowchart LR
    Internet["Internet"]

    subgraph Public["Publicly Reachable"]
      Web["Frontend Cloud Run public URL"]
      API["FastAPI Cloud Run public URL"]
    end

    subgraph AdminOnly["Restricted Admin Surface"]
      Flower["Flower Cloud Run IAM protected"]
      IAP["IAP SSH tunnel"]
    end

    subgraph PrivateOnly["Private Internal Modules"]
      Redis[("Memorystore Redis")]
      Postgres[("Cloud SQL PostgreSQL")]
      WorkerVM["Worker VM no external IP"]
      WorkerPools["Optional worker pools with private VPC egress"]
    end

    Internet --> Web
    Internet --> API
    Internet -. authenticated access only .-> Flower
    Internet -. operator access only .-> IAP

    IAP --> WorkerVM
    API --> Redis
    API --> Postgres
    WorkerVM --> Redis
    WorkerVM --> Postgres
    WorkerPools --> Redis
    WorkerPools --> Postgres
    Flower --> Redis
```

## Runtime Flow

```mermaid
sequenceDiagram
    participant U as User
    participant W as Frontend Cloud Run
    participant A as FastAPI Cloud Run
    participant R as Memorystore
    participant P as Cloud SQL
    participant L as celery-light
    participant H as celery-heavy
    participant B as celery-beat
    participant F as Flower Cloud Run

    U->>W: Load web app
    W->>A: API request
    A->>P: Read or write application data
    A->>R: Publish Celery task
    R-->>L: Deliver light task
    R-->>H: Deliver heavy task
    B->>R: Publish scheduled task
    L->>P: Persist task output
    H->>P: Persist task output
    A-->>W: Response
    W-->>U: Rendered UI
    F->>R: Inspect queues and workers
```

## Async Processing Flowchart

```mermaid
flowchart TD
    Start["User action from frontend"] --> FE["Frontend Cloud Run"]
    FE --> API["FastAPI Cloud Run"]
    API --> Decision{"Needs background processing?"}

    Decision -->|No| Sync["Handle request synchronously"]
    Sync --> DB["Write or read Cloud SQL"]
    DB --> Response["Return API response"]

    Decision -->|Yes| Enqueue["Push task to Memorystore Redis"]
    Enqueue --> QueueType{"Task type"}
    QueueType -->|light| Light["celery-light"]
    QueueType -->|heavy| Heavy["celery-heavy"]
    Light --> WorkerDB["Write output to Cloud SQL"]
    Heavy --> WorkerDB
    WorkerDB --> Poll["API reads task status and result"]
    Poll --> Response

    Beat["celery-beat"] -->|"scheduled tasks"| Enqueue
    Flower["Flower Cloud Run"] --> Monitor["Observe queue depth and worker status"]
    Monitor --> RedisView["Read broker state from Redis"]
```

## Module Communication Matrix

| Source module | Target module | Protocol / path | Public or private | Purpose |
| --- | --- | --- | --- | --- |
| Browser user | Frontend Cloud Run | HTTPS | Public | Load the web application |
| Browser user | FastAPI Cloud Run | HTTPS | Public | Direct API access if required |
| Frontend Cloud Run | FastAPI Cloud Run | HTTPS | Public ingress to API | Application API calls |
| FastAPI Cloud Run | Cloud SQL PostgreSQL | Private IP over VPC egress | Private | Read and write application data |
| FastAPI Cloud Run | Memorystore Redis | Private IP over VPC egress | Private | Publish Celery tasks and read task state |
| celery-beat | Memorystore Redis | Private IP | Private | Publish scheduled jobs |
| celery-light | Memorystore Redis | Private IP | Private | Consume light queue messages |
| celery-heavy | Memorystore Redis | Private IP | Private | Consume heavy queue messages |
| celery-light | Cloud SQL PostgreSQL | Private IP | Private | Persist task outputs |
| celery-heavy | Cloud SQL PostgreSQL | Private IP | Private | Persist task outputs |
| Flower Cloud Run | Memorystore Redis | Private IP over VPC egress | Private backend path | Inspect queues and workers |
| Admin operator | Flower Cloud Run | HTTPS with IAM auth | Restricted admin surface | View worker and queue state |
| Admin operator | Worker VM | IAP tunneled SSH | Restricted admin surface | VM operations and troubleshooting |
| GitHub Actions | Artifact Registry | Google API | Private control plane | Push images |
| GitHub Actions | Secret Manager | Google API | Private control plane | Update secrets |
| Cloud Run and workers | Secret Manager | Google API | Private control plane | Fetch env data and runtime secrets |

## Security Boundary Summary

### Publicly exposed modules

- `GriidAi-Frontend` on Cloud Run
- `FastAPI` on Cloud Run

These are the only modules intended for regular end-user internet traffic.

### Restricted admin modules

- `Flower` on Cloud Run with authentication
- `Worker VM` via IAP SSH only

These should not be anonymous public endpoints.

### Private internal modules

- `Memorystore Redis`
- `Cloud SQL PostgreSQL`
- `celery-light`
- `celery-heavy`
- `celery-beat`
- optional Cloud Run worker pools for Celery runtime

These are internal runtime components and should never be exposed directly to the public internet.

## Resource sizing

Start with these resources for limited-cost production:

| Component | Service | Starting size |
| --- | --- | --- |
| Frontend | Cloud Run | 1 vCPU, 512 MiB, min 0, max 3 |
| API | Cloud Run | 1 vCPU, 2 GiB, min 1, max 10 |
| Workers | Compute Engine | `e2-standard-4`, 50 GB `pd-balanced` |
| Flower | Cloud Run | 1 vCPU, 1 GiB, min 0, max 1 |
| Redis | Memorystore | Basic tier, 1 GB |
| PostgreSQL | Cloud SQL | PostgreSQL 16 Enterprise, 1 vCPU, 3840 MB RAM, 20 GB SSD |
| Image storage | Artifact Registry | 1 Docker repo |
| Secrets | Secret Manager | app env, worker env, web build env, DB password |

## Why this layout is the right fit

### Frontend

The frontend is a static Vite build served by Nginx in a container. Cloud Run is a good fit because it keeps the deployment path simple, supports autoscaling, and avoids managing another VM.

Attach the frontend service to `griidai-vpc` for consistency, but keep its ingress public. Browser clients still call the API using the configured public base URL unless you later introduce a proxy pattern.

### API

The FastAPI container is HTTP-facing and stateless. Cloud Run gives the API request-driven autoscaling while still allowing private egress into the VPC for Cloud SQL and Memorystore.

### Workers

Celery workers and beat are long-lived processes. The private VM remains the safer default here because the current worker design mounts local workspace and log directories. That is a signal that the workers are not fully stateless yet.

Cloud Run worker pools are supported in this deployment package as an alternative, but only after local disk assumptions have been removed or moved to durable external storage.

### Flower

Flower is an HTTP admin UI, so it is a better fit for a Cloud Run service than for a VM or worker pool. Deploy it as an authenticated service with VPC egress to Memorystore.

### Tile Services

Tile gateways should stay publicly reachable but attach to `griidai-vpc` with `all-traffic` egress when they need to call internal tile origin services. Tile origins should attach to the same VPC and use restricted ingress so they are not directly internet-facing.

### Redis

Memorystore removes Redis operations from the VM and gives a stable managed broker and result backend.

### PostgreSQL

Cloud SQL gives managed PostgreSQL backups, maintenance, and private connectivity. For your current scale, one zonal private-IP instance is enough. Later, you can scale storage, machine tier, and HA without redesigning the application layout.

For this deployment size, use Cloud SQL Enterprise edition instead of Enterprise Plus. It keeps cost lower and supports the 1 vCPU / 3840 MB custom shape that fits this workload tier.

## Secret strategy

Use four secrets:

- `APP_ENV_SECRET`
- `WORKER_ENV_SECRET`
- `WEB_BUILD_ENV_SECRET`
- `SQL_DB_PASSWORD_SECRET`

How they are used:

- `APP_ENV_SECRET` stores the FastAPI runtime env file.
- `WORKER_ENV_SECRET` stores the Celery and Flower runtime env file.
- `WEB_BUILD_ENV_SECRET` stores Vite build-time variables for the frontend, such as map keys.
- `SQL_DB_PASSWORD_SECRET` stores the Cloud SQL application user password.

The deployment scripts append infrastructure-derived values during deploy:

- Redis host and broker URLs
- Cloud SQL host and `POSTGRES_URL`
- frontend `VITE_API_BASE_URL`

## Scaling path

### Near-term scaling

- Increase Cloud Run API max instances.
- Increase worker replica count with [06_scale_workers.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/06_scale_workers.sh).
- Increase Flower Cloud Run memory only if the monitoring UI becomes heavy.
- Increase Cloud SQL tier and storage size.
- Increase Memorystore size.

### Later scaling without Kubernetes

- Add a second worker VM and run `celery-beat` only on one VM.
- Split heavy workers onto a dedicated VM if queue behavior diverges.
- If workers become stateless, move Celery to Cloud Run worker pools.
- Add Cloud Run custom domains and CDN in front of the frontend.
- Move to Cloud SQL HA when uptime requirements grow.

## Repository and CI/CD strategy

Keep the backend deployment automation in this repo and the frontend automation in the frontend repo.

### Backend repo responsibilities

- build API, Celery, and Flower images
- deploy API Cloud Run
- deploy workers on VM or Cloud Run worker pools
- deploy Flower on Cloud Run
- manage GCP bootstrap scripts and docs

### Frontend repo responsibilities

- build the frontend image from `GriidAi-Frontend`
- inject `VITE_API_BASE_URL`
- deploy the frontend Cloud Run service

This keeps release boundaries clean without forcing a repo split inside the backend system itself.

## Files in this deployment package

- [gcp-deployment-execution-guide.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-deployment-execution-guide.md)
- [gcp-module-communication-env-reference.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-module-communication-env-reference.md)
- [01_bootstrap_gcp.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/01_bootstrap_gcp.sh)
- [02_sync_secret_env_files.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/02_sync_secret_env_files.sh)
- [03_build_and_push_images.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/03_build_and_push_images.sh)
- [04_deploy_cloud_run_api.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/04_deploy_cloud_run_api.sh)
- [05_deploy_workers.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers.sh)
- [05_deploy_workers_vm.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_vm.sh)
- [05_deploy_workers_worker_pools.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_worker_pools.sh)
- [06_scale_workers.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/06_scale_workers.sh)
- [07_bootstrap_github_actions_identity.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/07_bootstrap_github_actions_identity.sh)
- [08_deploy_frontend_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/08_deploy_frontend_cloud_run.sh)
- [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh)
- [09_inventory_production_resources.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/09_inventory_production_resources.sh)
- [10_cleanup_production_resources.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/10_cleanup_production_resources.sh)
- [config.env.example](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/config.env.example)
- [gcp-worker-runtime-evaluation.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-worker-runtime-evaluation.md)
- [gcp-production-cleanup-guide.md](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/gcp-production-cleanup-guide.md)
- [templates-deploy-frontend-repo.yml](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/docs/templates-deploy-frontend-repo.yml)
