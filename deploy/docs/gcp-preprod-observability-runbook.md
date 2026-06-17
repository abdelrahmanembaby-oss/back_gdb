# Preprod Managed Prometheus And Grafana Runbook

## Goal

Add a lightweight preprod observability stack without Kubernetes:

- Managed Service for Prometheus sidecars on the FastAPI and Flower Cloud Run services
- Grafana on a private Compute Engine VM
- API `/metrics` scraped locally inside the Cloud Run revision
- Flower `/metrics` scraped locally inside the Flower Cloud Run revision
- Grafana access through an IAP SSH tunnel instead of a public endpoint

## Files to update

Update these preprod files before deployment:

- `deploy/env/preprod/config.env`
- `deploy/env/preprod/app.env`
- `deploy/env/preprod/secret-values.env`
- `deploy/env/preprod/prometheus.env`
- `deploy/env/preprod/grafana.env`

Review but usually do not edit:

- `deploy/scripts/gcp/04_deploy_cloud_run_api.sh`
- `deploy/scripts/gcp/11_deploy_flower_cloud_run.sh`
- `deploy/scripts/gcp/16_deploy_observability_vm.sh`

## What the deployment creates

- two Managed Service for Prometheus sidecars:
  - one in `griidai-preprod-api`
  - one in `griidai-preprod-flower`
- one private VM: `griidai-preprod-observability`
- one Grafana instance on `localhost:3000` inside the VM
- one API metrics token secret for operator curl checks
- two RunMonitoring config secrets:
  - one for the API service
  - one for the Flower service
- one Grafana admin password secret
- one IAP SSH firewall rule for the observability VM

## How the components communicate

### FastAPI

- the FastAPI Cloud Run service exposes the application on port `8000`
- the same Cloud Run revision also runs the Managed Service for Prometheus collector sidecar
- the collector scrapes the FastAPI `/metrics` endpoint over `localhost` inside the same revision
- the app still keeps the metrics token for operator curl checks from outside the revision

### Flower

- Flower runs as its own Cloud Run service
- the Flower revision also runs a Managed Service for Prometheus collector sidecar
- the collector scrapes Flower `/metrics` over `localhost` inside the Flower revision
- Flower reads Celery events from Redis and worker activity, so it is the best place to see task and worker state

### Prometheus collection path

- the two collector sidecars ship scraped metrics into Google Cloud Managed Service for Prometheus
- this means there is no self-hosted Prometheus VM to patch, scale, or back up in preprod
- the metric storage and query backend sits in Google Cloud Monitoring

### Grafana

- Grafana runs on the observability VM
- Grafana is provisioned with Google Cloud Monitoring as the default datasource
- Grafana queries the metrics written by the collector sidecars
- by default Grafana stays private on `localhost:3000` and is accessed through an IAP tunnel

## How to make the most of this setup

- use FastAPI metrics to watch request rate, latency, and error responses per revision
- use Flower for queue health, worker presence, active tasks, retries, and stuck tasks
- compare Grafana metric spikes with Cloud Run revision logs in the same time window
- keep environment labels such as `env=preprod` and `component=api` in your logs and inventory views so metrics and logs are easier to correlate
- use the API `/metrics` token only for direct validation checks; the collector sidecar does not need public access
- treat Grafana as the visualization layer and Cloud Logging as the request-by-request investigation layer

## Troubleshooting flow

### Slow or stuck API responses

1. check Grafana panels for request latency, error rate, and revision-level changes
2. pull Cloud Run revision logs for the slow time window
3. compare with Cloud SQL, Redis, or external dependency timing
4. if the issue is random, also inspect cold-start and concurrency settings in `deploy/env/preprod/config.env`

### Queue backlog or task failures

1. open Flower and confirm workers are connected
2. inspect task states, retries, and active queues
3. compare with worker-pool logs for `celery-light`, `celery-heavy`, or `celery-beat`
4. use Grafana to check whether backlog growth matches spikes in API-triggered task volume

### Metrics missing from Grafana

1. confirm the API or Flower revision deployed with observability enabled
2. check collector logs in Cloud Logging
3. confirm the RunMonitoring secret exists and was mounted by the deploy script
4. confirm Grafana can still query the Google Cloud Monitoring datasource from the VM

### Grafana reachable but empty

1. confirm the Google Cloud Monitoring datasource is present
2. confirm the VM runtime service account still has monitoring read permissions
3. widen the dashboard time range first, then verify collector logs

## Secret values to seed

Set these in `deploy/env/preprod/secret-values.env`:

```bash
PROMETHEUS_METRICS_TOKEN_VALUE="<long-random-token>"
GRAFANA_ADMIN_PASSWORD_VALUE="<strong-password>"
```

## Deploy order

Run from the backend repo root.

### 1. Bootstrap or refresh the environment prerequisites

```bash
bash deploy/scripts/gcp/01_bootstrap_gcp.sh deploy/env/preprod/config.env
```

This ensures the observability secrets exist and grants the runtime service account the Cloud Monitoring viewer and Secret Manager roles needed by Grafana and the managed collector sidecar configuration.
On the current preprod profile, the same bootstrap step also ensures the dedicated preprod VPC, private-services access, and the Cloud Router / NAT resources needed for the private observability VM.

### 2. Sync updated env files and seed values

```bash
bash deploy/scripts/gcp/02_sync_secret_env_files.sh deploy/env/preprod/config.env
```

### 3. Rebuild and redeploy the API

The API image changed because `/metrics` now supports same-instance localhost scrapes for the managed collector.

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh deploy/env/preprod/config.env api
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh deploy/env/preprod/config.env
```

### 4. Redeploy workers and Flower

Workers still run with Celery event emission enabled so Flower can publish task metrics.

```bash
bash deploy/scripts/gcp/05_deploy_workers.sh deploy/env/preprod/config.env
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh deploy/env/preprod/config.env
```

### 5. Deploy Grafana

```bash
bash deploy/scripts/gcp/16_deploy_observability_vm.sh deploy/env/preprod/config.env
```

### 6. Inventory the environment

```bash
bash deploy/scripts/gcp/09_inventory_environment_resources.sh deploy/env/preprod/config.env
```

## Access Grafana

Open an IAP tunnel from your machine to the private VM:

```bash
gcloud compute ssh griidai-preprod-observability \
  --zone us-east1-b \
  --tunnel-through-iap \
  -- -L 3000:localhost:3000
```

Then open:

```text
http://localhost:3000
```

Log in with:

- username: value from `GRAFANA_ADMIN_USER` in `deploy/env/preprod/grafana.env`
- password: latest value in `GRAFANA_ADMIN_PASSWORD_SECRET`

Grafana is provisioned with the Google Cloud Monitoring datasource as the default datasource.

If you want to expose Grafana on a GoDaddy-managed subdomain such as `preprod-grafana.griidai.com`, use:

- `deploy/docs/gcp-preprod-grafana-subdomain.md`

## Verify the stack

### API metrics endpoint

```bash
API_URL="$(gcloud run services describe griidai-preprod-api --region us-east1 --format='value(status.url)')"
TOKEN="$(gcloud secrets versions access latest --secret griidai-preprod-prometheus-metrics-token)"

curl -sS -H "Authorization: Bearer ${TOKEN}" "${API_URL}/metrics" | head
```

### Flower metrics endpoint

```bash
FLOWER_URL="$(gcloud run services describe griidai-preprod-flower --region us-east1 --format='value(status.url)')"

curl -sS "${FLOWER_URL}/metrics" | head
```

### Observability VM container

```bash
gcloud compute ssh griidai-preprod-observability \
  --zone us-east1-b \
  --tunnel-through-iap \
  --command "sudo docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'"
```

### Managed Prometheus collector logs

```bash
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="griidai-preprod-api" AND textPayload:"collector"' \
  --project griidai-pre-prod \
  --limit 20 \
  --freshness 1h
```

### Grafana VM logs

```bash
gcloud compute ssh griidai-preprod-observability \
  --zone us-east1-b \
  --tunnel-through-iap \
  --command "sudo docker logs griidai-grafana --tail 200"
```

## Day-2 operations

Redeploy the API service after any of these changes:

- `deploy/env/preprod/app.env`
- `deploy/env/preprod/prometheus.env`
- `deploy/env/preprod/secret-values.env`

Command:

```bash
bash deploy/scripts/gcp/04_deploy_cloud_run_api.sh deploy/env/preprod/config.env
```

Redeploy the Flower service after any of these changes:

- `deploy/env/preprod/worker.env`
- `deploy/env/preprod/prometheus.env`

Command:

```bash
bash deploy/scripts/gcp/11_deploy_flower_cloud_run.sh deploy/env/preprod/config.env
```

Redeploy Grafana after any of these changes:

- `deploy/env/preprod/grafana.env`
- `deploy/env/preprod/secret-values.env`

Command:

```bash
bash deploy/scripts/gcp/16_deploy_observability_vm.sh deploy/env/preprod/config.env
```

## Cleanup

The Grafana VM and observability secrets are included in the standard environment cleanup flow:

```bash
bash deploy/scripts/gcp/10_cleanup_environment_resources.sh deploy/env/preprod/config.env --execute
```
