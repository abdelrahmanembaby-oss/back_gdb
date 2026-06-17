# GCP Environment Deployment Strategy

## Scope

This `deploy/` stack keeps the current non-Kubernetes architecture and makes it environment-aware for `prod` and `preprod`.

Current project split:

- `preprod` runs in `griidai-pre-prod`
- `prod` runs in `griidai-prod`

## Final deployment shape

- FastAPI on Cloud Run
- React/Vite frontend from `../GriidAi-Frontend` on Cloud Run
- Global external HTTPS load balancer in front of the frontend
- Cloud CDN enabled on the frontend edge backend
- Global external HTTPS load balancer in front of the API
- Celery `light`, `heavy`, and `beat` on Cloud Run worker pools by default
- Flower on Cloud Run
- Managed Service for Prometheus sidecars on the preprod API and Flower Cloud Run services
- Grafana on a private preprod observability VM
- Vector tile gateway and origin on Cloud Run
- Raster tile gateway and origin on Cloud Run
- Cloud SQL PostgreSQL with private IP
- Memorystore Redis with private IP
- one dedicated GCS bucket per environment
- Secret Manager for runtime env files and secret values
- Artifact Registry for all container images
- GitHub Actions with Workload Identity Federation

## Network model

- `prod` defaults to `USE_CUSTOM_VPC=true`
- `prod` defaults to `NETWORK=griidai-vpc`
- `prod` defaults to `SUBNET=griidai-private-subnet`
- `prod` also keeps `REQUIRE_DEDICATED_PRIVATE_VPC=true` so it cannot drift back to the default VPC accidentally
- `preprod` now also defaults to `USE_CUSTOM_VPC=true` in its dedicated `griidai-pre-prod` project
- `preprod` defaults to `NETWORK=${RESOURCE_PREFIX}-vpc` and `SUBNET=${RESOURCE_PREFIX}-private-subnet`
- the scripts ensure private services access and Cloud Router / NAT resources for the dedicated preprod project as part of bootstrap
- public Cloud Run services remain public at ingress and use VPC attachment only for outbound access to private services
- when the global edge layer is enabled, production Cloud Run ingress should be `internal-and-cloud-load-balancing` so traffic enters through the load balancer rather than directly to the default Cloud Run URL

## Global edge model

For production, the `deploy/` stack now supports an optional edge layer:

- frontend: Global HTTPS load balancer + serverless NEG + Cloud CDN
- API: Global HTTPS load balancer + serverless NEG without CDN caching
- Google-managed certificates per hostname
- global static IPs for DNS cutover and stable certificates

Recommended production domains:

- `app.griidai.com` -> frontend edge IP
- `api.griidai.com` -> API edge IP

This keeps the frontend cacheable at the edge worldwide while preserving API correctness for dynamic traffic.

## Environment isolation

Each environment gets its own:

- Cloud Run services
- worker pools
- Cloud SQL instance
- Memorystore instance
- deployment bucket
- Secret Manager secrets
- one shared runtime service account
- Artifact Registry repository
- GitHub Actions deployer service account and WIF pool/provider

Tile-specific deployment settings are stored separately from the main application config in shared files under `deploy/env/common`. The main environment config points to those files through:

- `VECTOR_TILE_ENV_FILE`
- `RASTER_TILE_ENV_FILE`

The preprod observability stack also keeps non-secret settings in dedicated files under `deploy/env/preprod`:

- `PROMETHEUS_ENV_FILE`
- `GRAFANA_ENV_FILE`

## Naming convention

Resource naming is based on:

```text
RESOURCE_PREFIX=<app>-<environment>
```

Examples:

- `griidai-prod-api`
- `griidai-preprod-api`
- `griidai-prod-celery-light`
- `griidai-preprod-rastertiles-gateway`
- `griidai-prod-platform`
- `griidai-pre-prod-griidai-preprod-platform`

The intentional production exception is the canonical custom network default:

- `NETWORK=griidai-vpc`
- `SUBNET=griidai-private-subnet`

Preprod now follows the dedicated-project custom-VPC path too:

- `USE_CUSTOM_VPC=true`
- `NETWORK=${RESOURCE_PREFIX}-vpc`
- `SUBNET=${RESOURCE_PREFIX}-private-subnet`

## Service account model

The `deploy/` stack now uses:

- one shared runtime service account per environment
- one separate deployer service account per environment

For example:

- runtime: `griidai-prod-runtime@<project>.iam.gserviceaccount.com`
- deployer: `griidai-prod-github-deployer@<project>.iam.gserviceaccount.com`

The runtime account is reused across:

- API
- frontend
- Celery worker pools
- Flower
- vector tile origin and gateway
- raster tile origin and gateway

The deployer account remains separate on purpose so CI/CD permissions do not leak into the runtime identity.

The scripts also set clear display names and descriptions so the environment is obvious from IAM views.

## Labels and tags

The new `deploy/` scripts apply a standard label set to supported resources so cost reports, maintenance filters, and cleanup checks can be done per environment.

Default labels:

- `app`
- `env`
- `component`
- `managed_by`
- `stack`
- `owner`
- `cost_center`
- `business_unit`

Example for the production API service:

```text
app=griidai
env=prod
component=api
managed_by=deploy-scripts
stack=serverless
owner=platform
cost_center=griidai-prod
business_unit=geospatial-ai
```

Resources labeled by the new deployment flow include:

- Cloud Run services
- Cloud Run worker pools
- worker VM
- Cloud SQL
- Memorystore
- Artifact Registry repository
- environment bucket
- Secret Manager secrets
- observability VM
- Managed Service for Prometheus RunMonitoring config secrets

The worker VM also keeps environment-aware Compute Engine network tags for maintenance workflows.

## Shared bucket model

Each environment gets one bucket:

- `prod`: `griidai-prod-platform`
- `preprod`: `griidai-pre-prod-griidai-preprod-platform`

The API and workers receive `GCS_BUCKET` automatically during deployment. Tile services also use the same bucket, which keeps storage ownership clear per environment.

## Raster cost guardrail

The new raster deployment defaults both services to:

- `RASTER_ORIGIN_MIN_INSTANCES=0`
- `RASTER_GATEWAY_MIN_INSTANCES=0`
- `RASTER_ORIGIN_WEB_CONCURRENCY=1`
- `RASTER_GATEWAY_WEB_CONCURRENCY=1`

That keeps the raster stack eligible for scale-to-zero and avoids the old always-on idle spend caused by `min-instances=1`.

## Further best practices

- Keep the single runtime service account per environment only for runtime workloads. Continue to keep the GitHub deployer identity separate.
- If the runtime permission set grows too broad later, split by trust boundary rather than by every service. The first sensible split would be `public-runtime` and `internal-data-runtime`, not one service account per microservice.
- Export Cloud Billing data to BigQuery and group reports by `labels.env`, `labels.component`, and `labels.cost_center`.
- Set budget alerts separately for `prod` and `preprod` in their dedicated projects.
- Add log-based alerts for Cloud SQL connection failures, Memorystore connection failures, and worker-pool restarts per environment.
- Store only secret values in Secret Manager. Keep non-secret environment settings in the versioned env files under `deploy/env`.
- Treat `preprod` as a dress rehearsal for the production application stack, including the dedicated-project custom-VPC posture.
- Review the shared runtime service account IAM bindings every quarter so it does not quietly accumulate permissions that are no longer needed.
- Keep the frontend CDN enabled in production, but leave API CDN disabled unless you deliberately add cache-safe routes and headers for specific GET endpoints.
- Scale the platform in this order for global growth: edge/CDN hit rate, API max instances, worker-pool instances, database size, Redis size, then per-instance CPU / memory.
- Keep Grafana private in non-production. The current preprod design assumes access through an IAP SSH tunnel instead of a public load balancer.
- Keep production observability lighter at first. In the current rollout plan, `prod` does not create a dedicated Grafana VM yet.
- Keep the API metrics endpoint token-protected for operator checks, but allow same-instance localhost scrapes so the Managed Service for Prometheus sidecar can collect without exposing metrics publicly.
- Use Flower metrics for Celery visibility in preprod, and keep worker events enabled so Flower can publish useful queue and task metrics.
