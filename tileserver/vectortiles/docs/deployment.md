# Deployment Guide (Google Cloud Run)

This implementation follows Protomaps' Google Cloud deployment approach and adds an auth gateway for production security.

Reference: https://docs.protomaps.com/deploy/google-cloud

## Prerequisites

- gcloud CLI authenticated to target project
- Billing enabled
- Private GCS bucket for PMTiles
- Optional custom domain (recommended)

## 1) Configure environment

```bash
cp deploy/env.example deploy/env.sh
# Edit deploy/env.sh
```

Minimum values to set:

- `PROJECT_ID`
- `REGION`
- `PMTILES_BUCKET_SECRET`
- `PMTILES_BUCKET` (initial seed value for the bucket secret)
- `ALLOWED_ORIGINS`
- `API_KEY_SECRET`
- `API_KEYS_SECRET` (optional; comma-separated API keys)

If you enable `API_KEYS_SECRET`, provide secret seed value via:

- `API_KEYS_VALUE="key1,key2,key3"` (recommended as exported shell var before `create-secrets.sh`)
  or
- `API_KEYS_CSV="key1,key2,key3"` in `deploy/env.sh`

`PUBLIC_TILE_BASE_URL` options:

- `AUTO` (default in sample): uses gateway `run.app` URL
- `https://tiles.example.com`: recommended custom domain in production

## 2) Create/update secrets

```bash
./deploy/create-secrets.sh deploy/env.sh
```

This creates/updates:

- API key secret
- API keys secret (when `API_KEYS_SECRET` is configured and `API_KEYS_VALUE` provided)
- JWT signing secret (when `JWT_REQUIRED=true`)
- PMTiles bucket-name secret (`PMTILES_BUCKET_SECRET`)

Bucket name is read from `PMTILES_BUCKET` (or `PMTILES_BUCKET_VALUE`) and stored as a secret version.

## 3) Deploy services

```bash
./deploy/deploy.sh deploy/env.sh
```

This script:

- Enables required APIs
- Creates service accounts
- Resolves bucket name from `PMTILES_BUCKET_SECRET`
- Grants bucket/object read access to origin service account
- Builds gateway image with Cloud Build
- Deploys private origin service (`protomaps/go-pmtiles:v1.22.1`)
- Grants gateway SA permission to invoke origin
- Deploys public gateway service with Secret Manager bindings

## 4) Upload a tileset

```bash
source deploy/env.sh
BUCKET_NAME="$(gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET")"
./pipeline/upload_pmtiles.sh ./dist/example.pmtiles gs://${BUCKET_NAME}/example.pmtiles
```

## 5) Verify

```bash
curl -i \
  -H 'Origin: https://example.com' \
  -H 'X-API-Key: <API_KEY>' \
  https://<gateway-url>/example.json
```

If `JWT_REQUIRED=true`, add:

```bash
-H "Authorization: Bearer $(./deploy/mint-jwt.sh deploy/env.sh)"
```

## 6) Point frontend

Map source URL format:

- TileJSON: `https://<gateway-url>/<tileset>.json`
- Tile endpoint: `https://<gateway-url>/<tileset>/{z}/{x}/{y}.mvt`

Always include `X-API-Key`; include JWT when enabled.

## 7) Change bucket name later

Add a new secret version and roll origin service:

```bash
./deploy/update-bucket.sh --env-file deploy/env.sh --bucket <new-bucket-name>
```

Optional cleanup of old bucket IAM binding:

```bash
./deploy/update-bucket.sh --env-file deploy/env.sh --bucket <new-bucket-name> --remove-old-binding
```
