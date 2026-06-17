# Grafana Environment Dashboards Runbook

## Goal

Create two separate Grafana dashboards for troubleshooting and error review:

- one for `preprod`
- one for `prod`

The dashboards should stay environment-specific even if you eventually use one Grafana instance to view both.

## Current recommendation

Right now:

- `preprod` already has a private Grafana VM
- `prod` does not yet provision its own Grafana footprint

So the recommended short-term model is:

- keep using the preprod Grafana instance as the dashboard authoring surface
- add a second Google Cloud Monitoring datasource for the `griidai-prod` project only when you are ready to inspect production metrics in Grafana
- keep separate folders and dashboards for `preprod` and `prod`

If you do not want to grant the preprod Grafana access to the production project yet, use this runbook as the dashboard design guide and create the prod dashboard later when you add the datasource.

## Datasource model

### Preprod datasource

Existing datasource target:

- project: `assetrx-slr`

Use this for:

- `griidai-preprod-api`
- `griidai-preprod-flower`
- preprod Cloud Run metrics
- preprod worker-pool metrics
- preprod Cloud SQL / Redis health metrics

### Prod datasource

Add a second Google Cloud Monitoring datasource when needed:

- datasource name: `Google Cloud Monitoring - Prod`
- target project: `griidai-prod`

Recommended access model:

- grant the Grafana service account `Monitoring Viewer` on the `griidai-prod` project
- keep the datasource separate instead of mixing preprod and prod into one default datasource

## Folder structure in Grafana

Create two folders:

- `Preprod`
- `Prod`

Create one main troubleshooting dashboard in each folder:

- `Preprod - Platform Troubleshooting`
- `Prod - Platform Troubleshooting`

## Dashboard sections

Use the same section structure in both environments so operators can compare behavior quickly.

### 1. API health

Panels:

- request count
- request latency p50 / p95 / p99
- 4xx rate
- 5xx rate
- in-progress requests
- Cloud Run instance count

### 2. Worker and queue health

Panels:

- Flower queue depth
- active tasks
- failed tasks
- retried tasks
- celery-light worker pool instance health
- celery-heavy worker pool instance health
- celery-beat worker pool health

### 3. Tile services

Panels:

- vector gateway request rate
- vector gateway 4xx / 5xx count
- vector origin request rate
- raster gateway request rate
- raster gateway 4xx / 5xx count
- raster origin request rate

### 4. Stateful services

Panels:

- Cloud SQL CPU
- Cloud SQL memory
- Cloud SQL connection count
- Memorystore memory usage
- Memorystore connected clients
- Memorystore evictions or memory pressure if available

### 5. Edge and frontend

Panels:

- frontend request rate
- frontend latency
- load balancer request count
- CDN request count
- CDN cache hit ratio

### 6. Error investigation summary

Panels:

- API 5xx by revision
- worker restart or failure count
- tile gateway 401 / 403 / 5xx summary
- deploy marker annotations

## Recommended dashboard variables

For `preprod`:

- `project=assetrx-slr`
- `env=preprod`

For `prod`:

- `project=griidai-prod`
- `env=prod`

Add these variables where useful:

- `service_name`
- `component`
- `region`
- `revision_name`
- `worker_pool_name`

## Suggested dashboard annotations

Add annotations for:

- production deployments
- preprod deployments
- Cloud Run revision changes
- worker pool rollout timestamps

## Troubleshooting usage pattern

### If API requests are slow

Start with:

- API latency
- instance count
- Cloud SQL CPU and connections
- Redis memory and clients

Then compare against:

- worker queue backlog
- recent deploy annotations

### If jobs are stuck

Start with:

- Flower queue depth
- active task count
- retries / failures
- worker pool instance health

Then compare against:

- API-triggered task volume
- Redis memory pressure

### If tiles fail

Start with:

- vector or raster gateway 401 / 403 / 5xx panels
- origin request rate
- edge/frontend traffic panels if the issue is map-related

Then compare against:

- session-key validation mode
- deploy timestamps
- storage or origin-side errors in logs

## Keep prod and preprod separate

Even if one Grafana instance displays both, avoid a single mixed dashboard.

Use:

- separate folders
- separate dashboard names
- separate default datasource or project variable defaults

## Related docs

- `deploy/docs/gcp-preprod-observability-runbook.md`
- `deploy/docs/gcp-preprod-deployment-runbook.md`
- `deploy/docs/gcp-production-global-scale-guide.md`
