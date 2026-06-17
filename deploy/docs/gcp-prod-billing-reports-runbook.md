# GCP Production Billing Reports Runbook

## Goal

Review `prod` spend clearly for the production deployment that runs in the dedicated `griidai-prod` project.

Use this runbook to:

- filter Cloud Billing reports to production resources only
- save a few production-focused billing views in Cloud Console
- optionally enable a BigQuery export for deeper reporting later

This production runbook assumes:

- `prod` runs in the `griidai-prod` project
- `preprod` runs in `griidai-pre-prod`
- resource labels from the deployment scripts are applied consistently

## Production filters to use

Start with these filters when reviewing production cost:

- Project: `griidai-prod`
- Label `env`: `prod`

Then refine by component when needed:

- `component=api`
- `component=cloudsql`
- `component=memorystore`
- `component=frontend`
- `component=celery-light`
- `component=celery-heavy`
- `component=flower`
- `component=vectortiles-gateway`
- `component=vectortiles-origin`
- `component=rastertiles-gateway`
- `component=rastertiles-origin`

Useful secondary filters:

- Label `cost_center=griidai-prod`
- Location: `us-east1`
- Service or SKU for deeper breakdowns

## Recommended saved reports in Cloud Console

Create these saved reports in the Billing Reports page.

### 1. Prod total daily cost

Use:

- Project: `griidai-prod`
- Label `env=prod`
- Group by: `Project` or `None`
- Granularity: daily
- Time range: last 30 days

Suggested report name:

- `Prod - Daily Total Cost`

### 2. Prod cost by component

Use:

- Project: `griidai-prod`
- Label `env=prod`
- Group by: `Label: component`
- Granularity: daily

Suggested report name:

- `Prod - Cost By Component`

This is the fastest way to separate the standing floor from usage-driven services.

### 3. Prod cost by service

Use:

- Project: `griidai-prod`
- Label `env=prod`
- Group by: `Service`
- Granularity: daily

Suggested report name:

- `Prod - Cost By Service`

This helps you see whether Cloud Run, Cloud SQL, Redis, Load Balancing, CDN, or Storage is driving changes.

### 4. Prod edge and traffic cost

Use:

- Project: `griidai-prod`
- Label `env=prod`
- Filter services to:
  - Cloud Load Balancing
  - Cloud CDN
  - Cloud Storage
- Group by: `Service` or `SKU`

Suggested report name:

- `Prod - Edge And Traffic Cost`

### 5. Prod stateful baseline

Use:

- Project: `griidai`
- Label `env=prod`
- Filter services to:
  - Cloud SQL
  - Memorystore for Redis
  - Artifact Registry
  - Secret Manager
  - Cloud Storage
- Group by: `Service`

Suggested report name:

- `Prod - Stateful Baseline`

This report is useful for spotting the fixed monthly floor that remains even when traffic is low.

## How to read the results

### Mostly fixed baseline

These should remain relatively steady even when usage is low:

- Cloud SQL
- Memorystore
- worker pools
- retained bucket data
- Artifact Registry storage
- active Secret Manager versions
- load balancer forwarding rules

### Mostly usage-driven

These should rise and fall more with real traffic:

- Cloud Run request-driven services with `min=0`
- frontend traffic behind Cloud CDN
- API traffic through the edge
- raster and vector tile request volume
- Cloud Build minutes during deployments

## BigQuery export recommendation

For cleaner long-term reporting, enable Cloud Billing export to BigQuery for the billing account that funds the `griidai-prod` project.

Recommended dataset naming:

- project: a billing or finance project you control
- dataset: `gcp_billing_prod_reporting`

Recommended saved SQL views:

- `prod_cost_daily`
- `prod_cost_by_component_daily`
- `prod_cost_by_service_daily`
- `prod_edge_cost_daily`

If you export billing data, keep filtering by:

- project id = `griidai-prod`
- `labels.key = env`
- `labels.value = prod`

## Monthly review checklist

1. Open `Prod - Daily Total Cost`
2. Open `Prod - Cost By Component`
3. Compare current 7-day trend vs previous 30-day trend
4. Check whether load balancer/CDN costs are growing faster than expected
5. Check whether worker-pool cost is justified by queue load
6. Check whether Cloud SQL and Memorystore are still aligned with the current 100+ user target

## When to investigate further

Investigate immediately if:

- Cloud Run cost rises but request volume does not
- worker-pool cost rises without queue backlog
- Cloud SQL cost rises because of a tier change you did not expect
- CDN and load-balancer cost spike after a frontend release
- tile service cost spikes after raster or vector traffic changes

## Related docs

- `deploy/docs/gcp-cost-estimation-by-environment.md`
- `deploy/docs/gcp-production-global-scale-guide.md`
- `deploy/docs/gcp-environment-deployment-strategy.md`
