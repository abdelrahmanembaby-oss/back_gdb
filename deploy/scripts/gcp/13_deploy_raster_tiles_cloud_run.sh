#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION RUNTIME_SA_NAME RASTER_ORIGIN_SERVICE_NAME \
  RASTER_GATEWAY_SERVICE_NAME \
  RASTER_API_KEYS_SECRET RASTER_BUCKET_SECRET DEPLOYMENT_BUCKET_NAME

set_project
set_image_refs
set_runtime_service_account
set_memorystore_endpoint
print_build_state_summary "tiles" "tiles"
log_expected_image_ref "Raster origin" "${RASTER_ORIGIN_IMAGE}"
log_expected_image_ref "Raster gateway" "${RASTER_GATEWAY_IMAGE}"

grant_secret_role "${RASTER_API_KEYS_SECRET}" "serviceAccount:${RUNTIME_SA_EMAIL}"

build_cloud_run_network_args "${RASTER_ORIGIN_VPC_EGRESS:-private-ranges-only}"
set_common_labels "rastertiles-origin"

echo "Deploying private raster tile origin: ${RASTER_ORIGIN_SERVICE_NAME}"
gcloud run deploy "${RASTER_ORIGIN_SERVICE_NAME}" \
  --image "${RASTER_ORIGIN_IMAGE}" \
  --region "${REGION}" \
  --service-account "${RUNTIME_SA_EMAIL}" \
  --no-allow-unauthenticated \
  --port 8080 \
  --cpu "${RASTER_ORIGIN_CPU:-2}" \
  --memory "${RASTER_ORIGIN_MEMORY:-4Gi}" \
  --concurrency "${RASTER_ORIGIN_CONCURRENCY:-40}" \
  --min-instances "${RASTER_ORIGIN_MIN_INSTANCES:-0}" \
  --max-instances "${RASTER_ORIGIN_MAX_INSTANCES:-6}" \
  --timeout "${RASTER_ORIGIN_TIMEOUT:-300}" \
  --execution-environment gen2 \
  --ingress "${RASTER_ORIGIN_INGRESS:-internal}" \
  --labels "${COMMON_LABELS}" \
  --set-env-vars "^|^COG_BUCKET=${DEPLOYMENT_BUCKET_NAME}|COG_PREFIX=${RASTER_COG_PREFIX:-}|GCS_USE_ADC_TOKEN=true|CORS_ALLOWED_ORIGINS=${RASTER_ALLOWED_ORIGINS}|TILE_CACHE_CONTROL=public,max-age=3600|GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR|VSI_CACHE=TRUE|VSI_CACHE_SIZE=50000000|GDAL_HTTP_MULTIPLEX=YES|GDAL_HTTP_VERSION=2|CPL_VSIL_CURL_ALLOWED_EXTENSIONS=.vrt,.tif,.tiff,.ovr|CPL_VSIL_CURL_USE_HEAD=NO|CPL_MACHINE_IS_GCE=YES|DEBUG_PERF_ENABLED=${RASTER_DEBUG_PERF:-false}|WEB_CONCURRENCY=${RASTER_ORIGIN_WEB_CONCURRENCY:-1}" \
  "${CLOUD_RUN_NETWORK_ARGS[@]}"

RASTER_ORIGIN_URL="$(gcloud run services describe "${RASTER_ORIGIN_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

gcloud run services add-iam-policy-binding "${RASTER_ORIGIN_SERVICE_NAME}" \
  --region "${REGION}" \
  --member "serviceAccount:${RUNTIME_SA_EMAIL}" \
  --role "roles/run.invoker" >/dev/null

build_cloud_run_network_args "${RASTER_GATEWAY_VPC_EGRESS:-all-traffic}"
set_common_labels "rastertiles-gateway"

echo "Deploying public raster tile gateway: ${RASTER_GATEWAY_SERVICE_NAME}"
gcloud run deploy "${RASTER_GATEWAY_SERVICE_NAME}" \
  --image "${RASTER_GATEWAY_IMAGE}" \
  --region "${REGION}" \
  --service-account "${RUNTIME_SA_EMAIL}" \
  --allow-unauthenticated \
  --port 8080 \
  --cpu "${RASTER_GATEWAY_CPU:-1}" \
  --memory "${RASTER_GATEWAY_MEMORY:-512Mi}" \
  --concurrency "${RASTER_GATEWAY_CONCURRENCY:-120}" \
  --min-instances "${RASTER_GATEWAY_MIN_INSTANCES:-0}" \
  --max-instances "${RASTER_GATEWAY_MAX_INSTANCES:-20}" \
  --timeout "${RASTER_GATEWAY_TIMEOUT:-60}" \
  --execution-environment gen2 \
  --ingress "${RASTER_GATEWAY_INGRESS:-all}" \
  --labels "${COMMON_LABELS}" \
  --set-secrets "API_KEYS_CSV=${RASTER_API_KEYS_SECRET}:latest" \
  --set-env-vars "^|^ORIGIN_BASE_URL=${RASTER_ORIGIN_URL}|ORIGIN_REQUIRE_ID_TOKEN=true|ORIGIN_AUDIENCE=${RASTER_ORIGIN_URL}|ALLOW_API_KEY_QUERY=true|API_KEY_HEADER=x-api-key|ORIGIN_TIMEOUT_SECONDS=30|CORS_ALLOWED_ORIGINS=${RASTER_ALLOWED_ORIGINS}|ALLOWED_REFERER_HOSTS=${RASTER_ALLOWED_REFERER_HOSTS:-}|ENFORCE_WEB_ORIGIN=${RASTER_ENFORCE_WEB_ORIGIN:-true}|DEBUG_PERF_ENABLED=${RASTER_DEBUG_PERF:-false}|WEB_CONCURRENCY=${RASTER_GATEWAY_WEB_CONCURRENCY:-1}|USE_REDIS_KEYS=${RASTER_USE_REDIS_KEYS:-false}|REDIS_URL=$(build_memorystore_redis_url "${RASTER_REDIS_DB:-0}")|REDIS_HOST=${MEMORYSTORE_HOST}|REDIS_PORT=${MEMORYSTORE_PORT}|REDIS_AUTH_STRING=${REDIS_AUTH_STRING:-}|REDIS_DB=${RASTER_REDIS_DB:-0}|REDIS_KEY_PREFIX=${RASTER_REDIS_KEY_PREFIX:-active-session:}|REDIS_LOOKUP_TIMEOUT_SECONDS=${RASTER_REDIS_LOOKUP_TIMEOUT_SECONDS:-2}" \
  "${CLOUD_RUN_NETWORK_ARGS[@]}"

echo "Raster tile deployment complete."
log_cloud_run_service_release "Raster origin" "${RASTER_ORIGIN_SERVICE_NAME}" "${REGION}" "${RASTER_ORIGIN_IMAGE}"
log_cloud_run_service_release "Raster gateway" "${RASTER_GATEWAY_SERVICE_NAME}" "${REGION}" "${RASTER_GATEWAY_IMAGE}"
