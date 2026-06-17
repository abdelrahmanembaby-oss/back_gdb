# GriidAi Environment Deployment

This folder is the new environment-aware deployment surface for GCP. It keeps the existing Bash + `gcloud` approach, but adds:

- dedicated `prod` and `preprod` config and env files
- environment-prefixed resource naming
- per-environment Secret Manager secrets
- a shared deployment bucket per environment
- integrated deployment for backend, frontend, Flower, worker pools, vector tiles, and raster tiles
- preprod observability with Managed Service for Prometheus on Cloud Run and Grafana on a private VM
- one shared runtime service account per environment for all runtime services
- one separate deployer service account per environment for GitHub Actions
- environment labels for billing and maintenance filters
- explicit custom-VPC vs default-VPC switching
- optional global HTTPS load balancing with Cloud CDN for the frontend and global edge entry for the API

Current project split:

- `preprod` -> `assetrx-slr`
- `prod` -> `griidai-prod`

## Structure

- `deploy/env/prod`: `prod` config and env templates
- `deploy/env/preprod`: `preprod` config and env templates
- `deploy/env/common`: shared vector/raster tile env files used by deployment
- `deploy/scripts/gcp`: environment-aware deployment scripts
- `deploy/docs`: operator docs, runbooks, cleanup notes, environment-creation guide, CI/CD mapping, and production scaling guidance

## Fast path

```bash
bash deploy/scripts/gcp/14_deploy_environment.sh deploy/env/prod/config.env
```

Use `deploy/env/preprod/config.env` for preproduction.

For the full preprod deployment flow, use:

- `deploy/docs/gcp-preprod-deployment-runbook.md`

For the production edge and scaling model, start with:

- `deploy/docs/gcp-production-global-scale-guide.md`

For preprod Managed Service for Prometheus and Grafana rollout instructions, use:

- `deploy/docs/gcp-preprod-observability-runbook.md`

For optional GoDaddy subdomain and HTTPS steps for preprod Grafana, use:

- `deploy/docs/gcp-preprod-grafana-subdomain.md`

For production billing report setup, use:

- `deploy/docs/gcp-prod-billing-reports-runbook.md`

For environment-specific Grafana dashboard design guidance, use:

- `deploy/docs/gcp-grafana-environment-dashboards.md`
