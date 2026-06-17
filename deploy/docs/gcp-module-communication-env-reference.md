# GCP Module Communication And Environment Reference

## Public paths

- browser -> frontend Cloud Run over HTTPS
- browser -> API Cloud Run over HTTPS
- browser -> vector gateway over HTTPS
- browser -> raster gateway over HTTPS

## Private paths

- API -> Cloud SQL over private IP
- API -> Memorystore over private IP
- workers -> Cloud SQL over private IP
- workers -> Memorystore over private IP
- Flower -> Memorystore over private IP
- vector gateway -> vector origin over Cloud Run IAM-authenticated private path
- raster gateway -> raster origin over Cloud Run IAM-authenticated private path

## Deployment-injected variables

The new deploy scripts inject these values at runtime:

- `POSTGRES_HOST`
- `POSTGRES_PORT`
- `POSTGRES_DB`
- `POSTGRES_USER`
- `POSTGRES_PASSWORD`
- `POSTGRES_URL`
- `SQL_INSTANCE_CONNECTION_NAME`
- `REDIS_HOST`
- `REDIS_PORT`
- `REDIS_URL`
- `CELERY_BROKER_URL`
- `CELERY_RESULT_BACKEND`
- `GCS_BUCKET`
- `VITE_API_BASE_URL`

## User-managed values

These stay in the environment files:

- auth secrets and OAuth credentials
- SMTP credentials
- external API keys
- CORS allow-lists
- `FRONTEND_URL`
- `API_BASE_URL`
- `VECTOR_TILE_SERVER_URL`
- `RASTER_TILE_SERVER_URL`

## Secret Manager values

These are seeded from `secret-values.env` or bootstrap:

- Cloud SQL password
- Flower basic auth
- vector tile API keys
- raster tile API keys
- vector JWT secret when enabled
