#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?PROJECT_ID is required}"
REGION="${REGION:?REGION is required}"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT:?SERVICE_ACCOUNT is required}"
NETWORK="${NETWORK:?NETWORK is required}"
SUBNET="${SUBNET:?SUBNET is required}"
ORIGIN_SERVICE_NAME="${ORIGIN_SERVICE_NAME:-rtiles-origin}"
ORIGIN_IMAGE="${ORIGIN_IMAGE:-${REGION}-docker.pkg.dev/${PROJECT_ID}/rtiles/origin:latest}"
TITILER_BASE_IMAGE="${TITILER_BASE_IMAGE:-ghcr.io/developmentseed/titiler:latest}"
CORS_ALLOWED_ORIGINS="${CORS_ALLOWED_ORIGINS:-https://dev.main.com,http://localhost:5173}"
ORIGIN_VPC_EGRESS="${ORIGIN_VPC_EGRESS:-private-ranges-only}"
ORIGIN_INGRESS="${ORIGIN_INGRESS:-internal}"

# Existing secret names (change if your secret names differ).
COG_BUCKET_SECRET="${COG_BUCKET_SECRET:-rtiles-cog-bucket}"
ORIGIN_DEBUG_SECRET="${ORIGIN_DEBUG_SECRET:-rtiles-origin-debug-perf-enabled}"
# Optional object path prefix under the bucket. Keep empty for bucket root.
COG_PREFIX_VALUE="${COG_PREFIX_VALUE:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "Building origin image: ${ORIGIN_IMAGE}"
gcloud builds submit "${REPO_ROOT}/origin_service" \
  --project "${PROJECT_ID}" \
  --config "${REPO_ROOT}/deploy/cloudbuild-origin.yaml" \
  --substitutions "_IMAGE=${ORIGIN_IMAGE},_TITILER_BASE_IMAGE=${TITILER_BASE_IMAGE}"

echo "Deploying private origin service: ${ORIGIN_SERVICE_NAME}"
# If COG_PREFIX was previously configured as a secret env var, remove that binding
# first so it can be set as a literal env var in the same deploy workflow.
gcloud run services update "${ORIGIN_SERVICE_NAME}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --remove-secrets COG_PREFIX \
  >/dev/null 2>&1 || true

gcloud run deploy "${ORIGIN_SERVICE_NAME}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --image "${ORIGIN_IMAGE}" \
  --service-account "${SERVICE_ACCOUNT}" \
  --port 8080 \
  --cpu 4 \
  --memory 8Gi \
  --concurrency 120 \
  --min-instances 1 \
  --max-instances 20 \
  --timeout 300 \
  --no-allow-unauthenticated \
  --network "${NETWORK}" \
  --subnet "${SUBNET}" \
  --vpc-egress "${ORIGIN_VPC_EGRESS}" \
  --ingress "${ORIGIN_INGRESS}" \
  --set-secrets "COG_BUCKET=${COG_BUCKET_SECRET}:latest,DEBUG_PERF_ENABLED=${ORIGIN_DEBUG_SECRET}:latest" \
  --set-env-vars "^|^COG_PREFIX=${COG_PREFIX_VALUE}|GCS_USE_ADC_TOKEN=true|CORS_ALLOWED_ORIGINS=${CORS_ALLOWED_ORIGINS}|TILE_CACHE_CONTROL=public,max-age=3600|GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR|VSI_CACHE=TRUE|VSI_CACHE_SIZE=50000000|GDAL_HTTP_MULTIPLEX=YES|GDAL_HTTP_VERSION=2|CPL_VSIL_CURL_ALLOWED_EXTENSIONS=.vrt,.tif,.tiff,.ovr|CPL_VSIL_CURL_USE_HEAD=NO|CPL_MACHINE_IS_GCE=YES"

echo "Origin deployment complete."
echo "Grant your gateway service account run.invoker on ${ORIGIN_SERVICE_NAME} before testing."
