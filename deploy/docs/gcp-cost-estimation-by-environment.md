# GCP Cost Estimation By Environment

## Goal

This document separates the stack into:

- fixed baseline costs that continue even with no end-user traffic
- hybrid costs that keep a minimum warm footprint and then grow with usage
- usage-only costs that are effectively zero when there is no traffic

It is based on the current `deploy/` environment files and the current deployment scripts in this repository.

Current project split:

- `preprod` -> `griidai-pre-prod`
- `prod` -> `griidai-prod`

## Pricing assumptions

- Region: `us-east1`
- Pricing model: on-demand list pricing
- Cloud Run services use request-based billing
- Cloud Run worker pools use manual instance counts
- Estimates do not subtract free-tier credits
- Estimates do not include tax
- Estimates do not include internet egress, logging volume, or growth in stored data unless noted
- Monthly approximation uses `730` hours

## Billing mode legend

| Billing mode | Meaning |
| --- | --- |
| Fixed | Cost continues while the resource exists, even with no user traffic |
| Hybrid | There is a fixed floor, then more cost appears as traffic/work increases |
| Usage-only | Compute cost is effectively zero when the service is idle and scaled to zero |
| Retained-data | Cost depends on stored GB / active versions, so it continues even without live traffic |

## Preprod environment

### Core runtime components

| Component | Current technical spec | Approx cost / hr | Billing mode | Interpretation |
| --- | --- | ---: | --- | --- |
| Cloud SQL PostgreSQL | `1 vCPU`, `3.75 GiB RAM`, `10 GiB SSD` | `$0.0699` | Fixed | Provisioned DB cost continues regardless of traffic |
| Memorystore Redis | Basic tier, `1 GiB` (`M1`) | `$0.0490` | Fixed | Redis cost starts when the instance exists |
| FastAPI API | Cloud Run, `1 vCPU`, `2 GiB`, `min=0`, `max=2` | `$0.0000` at idle, `$0.1044` for one fully active instance hour, plus request charges | Usage-only | No warm floor because `min instances = 0` |
| Frontend web | Cloud Run, `1 vCPU`, `512 MiB`, `min=0`, `max=1` | `$0.0000` at idle, `$0.0909` for one fully active instance hour, plus request charges | Usage-only | Static frontend origin can scale to zero |
| Flower | Cloud Run, `1 vCPU`, `512 MiB`, `min=1`, `max=1` | `$0.0135` idle floor, up to `$0.0909` when the one instance is busy | Hybrid | This is a standing warm instance today |
| Celery light worker pool | Worker pool, `1 instance`, `1 vCPU`, `1 GiB` | `$0.0449` | Fixed | Manual worker-pool instance count means always-on cost |
| Celery heavy worker pool | Worker pool, `1 instance`, `1 vCPU`, `2 GiB` | `$0.0494` | Fixed | Always-on while instance count stays at `1` |
| Celery beat worker pool | Worker pool, `1 instance`, `1 vCPU`, `512 MiB` | `$0.0427` | Fixed | Always-on while instance count stays at `1` |
| Vector tile origin | Cloud Run, fixed by deploy script at `4 vCPU`, `8 GiB`, `min=0`, `max=2` | `$0.0000` at idle, `$0.4176` for one fully active instance hour | Usage-only | No compute charge when scaled to zero |
| Vector tile gateway | Cloud Run, `1 vCPU`, `512 MiB`, `min=0`, `max=3` | `$0.0000` at idle, `$0.0909` for one fully active instance hour | Usage-only | Zero compute cost when idle |
| Raster tile origin | Cloud Run, `1 vCPU`, `2 GiB`, `min=0`, `max=2` | `$0.0000` at idle, `$0.1044` for one fully active instance hour | Usage-only | Zero compute cost when idle |
| Raster tile gateway | Cloud Run, `1 vCPU`, `512 MiB`, `min=0`, `max=3` | `$0.0000` at idle, `$0.0909` for one fully active instance hour | Usage-only | Zero compute cost when idle |
| Grafana observability VM | Compute Engine `e2-medium` | `$0.0335` VM compute only | Fixed | VM compute is always billed while running |

### Preprod fixed baseline

This is the minimum core runtime floor before counting retained storage, secrets, logs, build minutes, or egress:

| Baseline group | Approx cost / hr | Approx cost / day | Approx cost / 30-day month |
| --- | ---: | ---: | ---: |
| Core fixed runtime floor | `$0.3029` | `$7.27` | `$221.10` |

This fixed floor is driven mostly by:

- Cloud SQL
- Memorystore
- always-on worker pools
- Flower `min=1`
- the Grafana VM

## Production environment

### Core runtime components

| Component | Current technical spec | Approx cost / hr | Billing mode | Interpretation |
| --- | --- | ---: | --- | --- |
| Cloud SQL PostgreSQL | `2 vCPU`, `7.5 GiB RAM`, `50 GiB SSD` | `$0.1467` | Fixed | Always billed while provisioned |
| Memorystore Redis | Basic tier, `4 GiB` (`M1`) | `$0.1960` | Fixed | Always billed while provisioned |
| FastAPI API | Cloud Run, `2 vCPU`, `4 GiB`, `min=2`, `max=12` | `$0.1080` idle floor for the two warm instances, up to `$0.2088` per fully active instance hour, plus request charges | Hybrid | Production keeps warm API capacity |
| Frontend web | Cloud Run, `1 vCPU`, `512 MiB`, `min=1`, `max=6` | `$0.0135` idle floor, up to `$0.0909` for one fully active instance hour | Hybrid | One warm SPA origin instance is kept ready |
| Celery light worker pool | Worker pool, `2 instances`, each `2 vCPU`, `4 GiB` | `$0.1975` total | Fixed | Manual worker-pool instances are always billed |
| Celery heavy worker pool | Worker pool, `2 instances`, each `2 vCPU`, `6 GiB` | `$0.2153` total | Fixed | Manual worker-pool instances are always billed |
| Celery beat worker pool | Worker pool, `1 instance`, `1 vCPU`, `1 GiB` | `$0.0449` | Fixed | Always billed while instance count stays at `1` |
| Flower | Cloud Run, `1 vCPU`, `1 GiB`, `min=0`, `max=1` | `$0.0000` at idle, `$0.0954` for one fully active instance hour | Usage-only | No standing compute floor in prod |
| Vector tile origin | Cloud Run, fixed by deploy script at `4 vCPU`, `8 GiB`, `min=0`, `max=4` | `$0.0000` at idle, `$0.4176` for one fully active instance hour | Usage-only | Scales to zero |
| Vector tile gateway | Cloud Run, `1 vCPU`, `512 MiB`, `min=0`, `max=8` | `$0.0000` at idle, `$0.0909` for one fully active instance hour | Usage-only | Scales to zero |
| Raster tile origin | Cloud Run, `2 vCPU`, `4 GiB`, `min=0`, `max=4` | `$0.0000` at idle, `$0.2088` for one fully active instance hour | Usage-only | Scales to zero |
| Raster tile gateway | Cloud Run, `1 vCPU`, `512 MiB`, `min=0`, `max=8` | `$0.0000` at idle, `$0.0909` for one fully active instance hour | Usage-only | Scales to zero |
| Global external load balancer forwarding rules | Two HTTPS entry points still fall inside the first-5-rule bundle | `$0.0250` | Fixed | This is the standing edge routing floor |
| Cloud CDN | Enabled for web only | No fixed hourly fee by itself; charged by traffic and cache lookups | Usage-only | CDN cost appears only when users fetch content |

Production does not currently include a dedicated Grafana VM baseline. That observability footprint remains a preprod-only cost for now.

### Production fixed baseline

This is the minimum core runtime floor before counting retained storage, CDN traffic, LB data processing, logs, build minutes, or egress:

| Baseline group | Approx cost / hr | Approx cost / day | Approx cost / 30-day month |
| --- | ---: | ---: | ---: |
| Core fixed runtime floor | `$0.9469` | `$22.73` | `$691.25` |

This fixed floor is driven mostly by:

- Cloud SQL
- Redis
- warm API and web instances
- always-on worker pools
- global load-balancer forwarding rule charge

## Shared storage, build, secret, and edge components

These are not tied to one request path, but they matter for real monthly bills.

| Component | Current technical basis | Approx cost / hr | Billing mode | Notes |
| --- | --- | ---: | --- | --- |
| Deployment bucket (Cloud Storage Standard) | Standard storage in `us-east1` | `$0.000030137` per GiB stored | Retained-data | Stored data costs continue even if no users are active |
| Cloud Storage operations | Bucket reads/writes/listing | Class A `$0.005 / 1,000`, Class B `$0.0004 / 1,000` for Standard storage | Usage-only | Operation charges depend on app behavior, ingestion, and tile/object reads |
| Artifact Registry | Container image storage | `$0.000136986` per GB stored after first `0.5 GB` free | Retained-data | Old images keep costing until cleaned up |
| Secret Manager active versions | Runtime secrets stored per environment | `$0.000082192` per active version-hour | Retained-data | Active versions cost even if applications are idle |
| Secret Manager access operations | Secret reads by deploy/runtime | `$0.03 / 10,000` ops | Usage-only | Access-heavy deploys and service restarts raise this |
| Cloud SQL backups | Backup storage actually retained | `$0.000109589` per GiB-hour | Retained-data | Grows with backup volume retained |
| Cloud Build default pool | Default `e2-standard-2` build worker | `$0.006 / minute` (`$0.36 / hour`) while a build is running | Usage-only | Build cost depends on deploy frequency and build duration |
| Cloud Build optional faster worker | `e2-highcpu-8` build worker | `$0.0156 / minute` (`$0.936 / hour`) while a build is running | Usage-only | Faster builds cost more per minute |
| Global load balancer data processing | External Application Load Balancer | `$0.008 / GiB` inbound and `$0.008 / GiB` outbound in `us-east1` | Usage-only | Applies when prod edge is enabled and traffic passes through it |
| Cloud CDN cache lookup | Web CDN requests | `$0.0075 / 10,000` lookups | Usage-only | Charged on GET / HEAD lookups |
| Cloud CDN cache fill | North America / Europe cache fill | `$0.01 / GiB` | Usage-only | Depends on cache misses and edge fill volume |
| Cloud CDN cache data transfer out | CDN egress to users | `$0.02` to `$0.20 / GiB` depending on destination geography | Usage-only | Global users increase this line significantly |
| Cloud NAT (if used for VM egress) | Public NAT gateway | `$0.0014 * VM count / hour` up to `32` VMs, plus `$0.045 / GiB` processed and `$0.005 / hour` per NAT external IP | Hybrid | Mainly relevant when VM-based egress is involved |

## Components that are closest to "no usage, no cost"

These are the best candidates when you want the bill to move with real traffic:

- preprod API
- preprod web
- prod Flower
- vector tile origin and gateway
- raster tile origin and gateway
- Cloud CDN traffic and cache lookups
- Cloud Build minutes

## Components that keep charging even with no users

These are your true monthly floor:

- Cloud SQL
- Memorystore
- worker pools with manual instances
- any Cloud Run service with `min instances > 0`
- Grafana VM in preprod
- load balancer forwarding rules in prod
- retained bucket data
- retained Artifact Registry images
- active Secret Manager versions
- retained Cloud SQL backups

## Practical recommendation

If the goal is to reduce the bill during low-traffic periods:

1. Reduce always-on worker-pool instance counts first.
2. Keep Cloud Run services at `min=0` unless low latency truly requires warm instances.
3. Clean up old container images in Artifact Registry.
4. Keep bucket growth, backup retention, and secret-version sprawl under control.
5. Treat global edge, CDN traffic, and egress as true traffic multipliers for worldwide usage.
