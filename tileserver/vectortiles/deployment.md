# 1. Set shell vars and authenticate

```
cd /Users/prem/Documents/code_codex/tileserver

export PROJECT_ID="assetrx-slr"
export REGION="us-east1"
export VECTOR_BUCKET="griidai-vtiles"

gcloud auth login
gcloud auth application-default login
gcloud config set project "${PROJECT_ID}"
gcloud config set run/region "${REGION}"

```
# 2. Create private vector bucket (skip if already exists)
```
gcloud storage buckets create "gs://${VECTOR_BUCKET}" \
  --project "${PROJECT_ID}" \
  --location "${REGION}" \
  --uniform-bucket-level-access

gcloud storage buckets update "gs://${VECTOR_BUCKET}" --public-access-prevention=enforced
```

# 3. Prepare production env file
```
cp /Users/prem/Documents/code_codex/tileserver/deploy/env.example \
   /Users/prem/Documents/code_codex/tileserver/deploy/env.sh
```
Edit env.sh to production values:
```
PROJECT_ID="assetrx-slr"
REGION="us-east1"
PMTILES_BUCKET="griidai-vtiles"
PUBLIC_TILE_BASE_URL="https://devvtiles.griidai.com"
ALLOWED_ORIGINS="https://example.com"
ALLOWED_REFERER_HOSTS="example.com"
USE_REDIS_KEYS="false"
REDIS_DB="0"
REDIS_KEY_PREFIX="active-session:"

```

# 4. Create/update secrets
```
cd /Users/prem/Documents/code_codex/vtiles_cloudrun

export API_KEYS_VALUE="keyA_prod,keyB_prod,keyC_prod"

./deploy/create-secrets.sh ./deploy/env.sh

```

# 5. Deploy Cloud Run services (gateway + private origin)
```
./deploy/deploy.sh /Users/prem/Documents/code_codex/tileserver/deploy/env.sh
```

# 6. Build PMTiles from source data and upload

# Example: shapefile -> PMTiles
```
./pipeline/build_pmtiles_docker.sh \
  --input /absolute/path/to/buildings.shp \
  --output /Users/prem/Documents/code_codex/tileserver/dist/buildings.pmtiles \
  --layer buildings \
  --min-zoom 10 \
  --max-zoom 16

source /Users/prem/Documents/code_codex/tileserver/deploy/env.sh
BUCKET_NAME="$(gcloud secrets versions access latest --secret "${PMTILES_BUCKET_SECRET}")"

./pipeline/upload_pmtiles.sh \
  /Users/prem/Documents/code_codex/tileserver/dist/buildings.pmtiles \
  "gs://${BUCKET_NAME}/buildings.pmtiles"
```

# 7. Verify production endpoint
```
source /Users/prem/Documents/code_codex/tileserver/deploy/env.sh

GATEWAY_URL="$(gcloud run services describe "${GATEWAY_SERVICE}" --region "${REGION}" --format='value(status.url)')"
API_KEY="$(gcloud secrets versions access latest --secret "${API_KEYS_SECRET}")"

curl -i \
  -H "Origin: https://example.com" \
  -H "X-API-Key: ${API_KEY}" \
  "${GATEWAY_URL}/buildings.json"
```

# 8. Optional: map custom domain to gateway

```
source /Users/prem/Documents/code_codex/tileserver/deploy/env.sh

gcloud beta run domain-mappings create \
  --service "${GATEWAY_SERVICE}" \
  --domain "tiles.example.com" \
  --region "${REGION}"

gcloud beta run domain-mappings describe \
  --domain "tiles.example.com" \
  --region "${REGION}" \
  --format=yaml
```

# 9. For future bucket changes without full redeploy:

```
/Users/prem/Documents/code_codex/tileserver/deploy/update-bucket.sh \
  --env-file /Users/prem/Documents/code_codex/tileserver/deploy/env.sh \
  --bucket <new-private-pmtiles-bucket>
```
Optional cleanup of old bucket IAM binding:

```
./deploy/update-bucket.sh --env-file ./deploy/env.sh --bucket <new-bucket-name> --remove-old-binding

```
Verify origin is using new bucket

```
source /Users/prem/Documents/code_codex/tileserver/deploy/env.sh
gcloud run services describe "$ORIGIN_SERVICE" \
  --region "$REGION" \
  --format="yaml(spec.template.spec.containers[0].args)"
```

# 9. Update ALLOWED_ORIGINS CORS settings

```
gcloud run services update "$GATEWAY_SERVICE" \
  --region "$REGION" \
  --update-env-vars "^##^ALLOWED_ORIGINS=https://example.com,http://localhost:5173,https://dev.main.com"
```
