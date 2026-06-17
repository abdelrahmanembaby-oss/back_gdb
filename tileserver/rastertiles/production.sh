cd /Users/prem/Documents/code_codex/tileserver/rastertiles
# 1. Set production variables.

export PROJECT_ID="assetrx-slr"
export REGION="us-east1"

export AR_REPO="rtiles"
export ORIGIN_SERVICE_NAME="prod-rtiles-origin"
export GATEWAY_SERVICE_NAME="prod-rtiles-gateway"

export ORIGIN_SA_EMAIL="rtiles-origin-sa@${PROJECT_ID}.iam.gserviceaccount.com"
export GATEWAY_SA_EMAIL="rtiles-gateway-sa@${PROJECT_ID}.iam.gserviceaccount.com"

export COG_BUCKET="griidai-assets"
export COG_PREFIX_VALUE=""

export API_KEYS_CSV="lEf6Cj8jJR8C5Nfa4GREKCX9FqTS2FtKyq9Rdf4pnkQ=,5YK4+o1maNA/JdSermY4Ne43aIbMx/zDJ5R8WqWc4LU="
export DEBUG_PERF_ENABLED="true"

export CORS_ALLOWED_ORIGINS="https://app.griidai.com,http://localhost:5173"
export ENFORCE_WEB_ORIGIN="true"

export TITILER_BASE_IMAGE="ghcr.io/developmentseed/titiler:latest"


gcloud auth login
gcloud config set project "${PROJECT_ID}"

# Enable required APIs (safe to run repeatedly).
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  storage.googleapis.com

# Ensure Artifact Registry repo exists.
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="Raster tile service images" || true

#Ensure Cloud Build can push images.
export PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export CLOUDBUILD_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${CLOUDBUILD_SA}" \
  --role="roles/artifactregistry.writer"

#Grant origin access to bucket + secrets.
export BUCKET_NAME="${COG_BUCKET}"
export ORIGIN_SERVICE_ACCOUNT_EMAIL="${ORIGIN_SA_EMAIL}"

bash /Users/prem/Documents/code_codex/tileserver/rastertiles/deploy/grant_origin_bucket_access.sh
#Grant gateway secret access.

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${GATEWAY_SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor"

# Upsert required secrets.
upsert_secret () {
  local name="$1"
  local value="$2"
  if gcloud secrets describe "$name" --project "${PROJECT_ID}" >/dev/null 2>&1; then
    printf "%s" "$value" | gcloud secrets versions add "$name" --project "${PROJECT_ID}" --data-file=-
  else
    printf "%s" "$value" | gcloud secrets create "$name" --project "${PROJECT_ID}" --replication-policy="automatic" --data-file=-
  fi
}

upsert_secret "rtiles-cog-bucket" "${COG_BUCKET}"
upsert_secret "rtiles-origin-debug-perf-enabled" "${DEBUG_PERF_ENABLED}"
upsert_secret "rtiles-gateway-api-keys-csv" "${API_KEYS_CSV}"
upsert_secret "rtiles-gateway-debug-perf-enabled" "${DEBUG_PERF_ENABLED}"

#Deploy private origin service.

export SERVICE_ACCOUNT="${ORIGIN_SA_EMAIL}"
export ORIGIN_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/origin:latest"
export COG_BUCKET_SECRET="rtiles-cog-bucket"
export ORIGIN_DEBUG_SECRET="rtiles-origin-debug-perf-enabled"

bash /Users/prem/Documents/code_codex/tileserver/rastertiles/deploy/deploy_origin.sh
#Save origin URL to Secret Manager for gateway.

export ORIGIN_URL="$(gcloud run services describe "${ORIGIN_SERVICE_NAME}" --region "${REGION}" --project "${PROJECT_ID}" --format='value(status.url)')"
upsert_secret "rtiles-origin-url" "${ORIGIN_URL}"

#Deploy public gateway service.

export SERVICE_ACCOUNT="${GATEWAY_SA_EMAIL}"
export GATEWAY_IMAGE="${REGION}-docker.pkg.app/${PROJECT_ID}/${AR_REPO}/gateway:latest"
export API_KEYS_SECRET="rtiles-gateway-api-keys-csv"
export ORIGIN_URL_SECRET="rtiles-origin-url"
export GATEWAY_DEBUG_SECRET="rtiles-gateway-debug-perf-enabled"

bash /Users/prem/Documents/code_codex/tileserver/rastertiles/deploy/deploy_gateway.sh

#Allow gateway to invoke private origin.

export GATEWAY_SERVICE_ACCOUNT_EMAIL="${GATEWAY_SA_EMAIL}"

bash /Users/prem/Documents/code_codex/tileserver/rastertiles/deploy/grant_gateway_invoker.sh

#Production smoke test.

export GATEWAY_URL="$(gcloud run services describe "${GATEWAY_SERVICE_NAME}" --region "${REGION}" --project "${PROJECT_ID}" --format='value(status.url)')"
export API_KEY_TEST="<one-valid-prod-key>"

# Include Origin header because ENFORCE_WEB_ORIGIN=true
curl -i \
  -H "Origin: https://app.griidai.com" \
  "${GATEWAY_URL}/guid/merged_buildings/0/0/0.png?api_key=${API_KEY_TEST}"

#If you use custom domain mapping (xyz.main.com), final endpoint is:

https://devrtiles.griidai.com/guid/merged_buildings/{z}/{x}/{y}.png?api_key=<key>
