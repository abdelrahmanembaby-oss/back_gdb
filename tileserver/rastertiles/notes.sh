cd /Users/prem/Documents/rtiles_cloudrun

export PROJECT_ID="assetrx-slr"
export REGION="us-east1"
export AR_REPO="rtiles"
export ORIGIN_SERVICE_NAME="rtiles-origin"
export GATEWAY_SERVICE_NAME="rtiles-gateway"
export ORIGIN_SA_NAME="rtiles-origin-sa"
export GATEWAY_SA_NAME="rtiles-gateway-sa"
export ORIGIN_SA_EMAIL="${ORIGIN_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
export GATEWAY_SA_EMAIL="${GATEWAY_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
export COG_BUCKET="griidai-assets"
export COG_PREFIX=""

export SERVICE_ACCOUNT="rtiles-origin-sa@${PROJECT_ID}.iam.gserviceaccount.com"
export ORIGIN_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/rtiles/origin:latest"
export COG_BUCKET_SECRET="rtiles-cog-bucket"
export ORIGIN_DEBUG_SECRET="rtiles-origin-debug-perf-enabled"
export COG_PREFIX_VALUE=""   # keep empty if files are at bucket root


export API_KEYS_CSV="lEf6Cj8jJR8C5Nfa4GREKCX9FqTS2FtKyq9Rdf4pnkQ=,5YK4+o1maNA/JdSermY4Ne43aIbMx/zDJ5R8WqWc4LU="
export API_KEY_TEST="lEf6Cj8jJR8C5Nfa4GREKCX9FqTS2FtKyq9Rdf4pnkQ="
export DEBUG_PERF_ENABLED="true"
export TITILER_BASE_IMAGE="ghcr.io/developmentseed/titiler:latest"

# 2) Auth + APIs
# gcloud auth logins
gcloud config set project "${PROJECT_ID}"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com iam.googleapis.com iamcredentials.googleapis.com storage.googleapis.com

# 3) Artifact Registry + Service Accounts
gcloud artifacts repositories create "${AR_REPO}" --repository-format=docker --location="${REGION}" --description="Raster tile service images" || true
gcloud iam service-accounts create "${ORIGIN_SA_NAME}" --display-name="Raster Tiles Origin Service Account" || true
gcloud iam service-accounts create "${GATEWAY_SA_NAME}" --display-name="Raster Tiles Gateway Service Account" || true

# 4) IAM
gcloud projects add-iam-policy-binding "${PROJECT_ID}" --member="serviceAccount:${ORIGIN_SA_EMAIL}" --role="roles/secretmanager.secretAccessor"
gcloud storage buckets add-iam-policy-binding "gs://${COG_BUCKET}" --member="serviceAccount:${ORIGIN_SA_EMAIL}" --role="roles/storage.objectViewer"
gcloud projects add-iam-policy-binding "${PROJECT_ID}" --member="serviceAccount:${GATEWAY_SA_EMAIL}" --role="roles/secretmanager.secretAccessor"
export PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export CLOUDBUILD_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"
gcloud projects add-iam-policy-binding "${PROJECT_ID}" --member="serviceAccount:${CLOUDBUILD_SA}" --role="roles/artifactregistry.writer"

# 5) Secrets
upsert_secret () { local name="$1"; local value="$2"; if gcloud secrets describe "$name" --project "${PROJECT_ID}" >/dev/null 2>&1; then printf "%s" "$value" | gcloud secrets versions add "$name" --project "${PROJECT_ID}" --data-file=-; else printf "%s" "$value" | gcloud secrets create "$name" --project "${PROJECT_ID}" --replication-policy="automatic" --data-file=-; fi; }
upsert_secret "rtiles-cog-bucket" "${COG_BUCKET}"
upsert_secret "rtiles-cog-prefix" "${COG_PREFIX}"
upsert_secret "rtiles-origin-debug-perf-enabled" "${DEBUG_PERF_ENABLED}"
upsert_secret "rtiles-gateway-api-keys-csv" "${API_KEYS_CSV}"
upsert_secret "rtiles-gateway-debug-perf-enabled" "${DEBUG_PERF_ENABLED}"

# 6) Local sample TIFF -> COG -> GCS
bash /Users/prem/Documents/rtiles_cloudrun/pipeline/download_sample_and_upload_cog.sh "gs://${COG_BUCKET}/guid/merged_buildings.tif" /tmp/rtiles_sample

# 7) Deploy origin
export SERVICE_ACCOUNT="${ORIGIN_SA_EMAIL}"
export COG_BUCKET_SECRET="rtiles-cog-bucket"
export COG_PREFIX_SECRET="rtiles-cog-prefix"
export ORIGIN_DEBUG_SECRET="rtiles-origin-debug-perf-enabled"
export ORIGIN_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/origin:latest"
bash /Users/prem/Documents/rtiles_cloudrun/deploy/deploy_origin.sh

# 8) Save origin URL secret
export ORIGIN_URL="$(gcloud run services describe "${ORIGIN_SERVICE_NAME}" --region "${REGION}" --project "${PROJECT_ID}" --format='value(status.url)')"
upsert_secret "rtiles-origin-url" "${ORIGIN_URL}"

# 9) Deploy gateway
export SERVICE_ACCOUNT="${GATEWAY_SA_EMAIL}"
export API_KEYS_SECRET="rtiles-gateway-api-keys-csv"
export ORIGIN_URL_SECRET="rtiles-origin-url"
export GATEWAY_DEBUG_SECRET="rtiles-gateway-debug-perf-enabled"
export GATEWAY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/gateway:latest"
bash /Users/prem/Documents/rtiles_cloudrun/deploy/deploy_gateway.sh

# 10) Allow gateway -> origin invoke
export GATEWAY_SERVICE_ACCOUNT_EMAIL="${GATEWAY_SA_EMAIL}"
bash /Users/prem/Documents/rtiles_cloudrun/deploy/grant_gateway_invoker.sh

# 11) Test
export GATEWAY_URL="$(gcloud run services describe "${GATEWAY_SERVICE_NAME}" --region "${REGION}" --project "${PROJECT_ID}" --format='value(status.url)')"
curl "${GATEWAY_URL}/healthz"
curl -i "${GATEWAY_URL}/guid/merged_buildings/0/0/0.png?api_key=${API_KEY_TEST}"



cd /Users/prem/Documents/rtiles_cloudrun


export CORS_ALLOWED_ORIGINS="https://dev.griidai.com,http://localhost:5173"
export ENFORCE_WEB_ORIGIN="false"

# keep your existing deploy vars too
export SERVICE_ACCOUNT="rtiles-origin-sa@${PROJECT_ID}.iam.gserviceaccount.com"
export ORIGIN_SERVICE_NAME="rtiles-origin"
export ORIGIN_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/rtiles/origin:latest"
export COG_BUCKET_SECRET="rtiles-cog-bucket"
export ORIGIN_DEBUG_SECRET="rtiles-origin-debug-perf-enabled"
export COG_PREFIX_VALUE=""

bash /Users/prem/Documents/rtiles_cloudrun/deploy/deploy_origin.sh

export SERVICE_ACCOUNT="rtiles-gateway-sa@${PROJECT_ID}.iam.gserviceaccount.com"
export GATEWAY_SERVICE_NAME="rtiles-gateway"
export GATEWAY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/rtiles/gateway:latest"
export API_KEYS_SECRET="rtiles-gateway-api-keys-csv"
export ORIGIN_URL_SECRET="rtiles-origin-url"
export GATEWAY_DEBUG_SECRET="rtiles-gateway-debug-perf-enabled"

bash /Users/prem/Documents/rtiles_cloudrun/deploy/deploy_gateway.sh
