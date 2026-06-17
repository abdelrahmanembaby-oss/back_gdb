#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION ARTIFACT_REPO IMAGE_TAG \
  RUNTIME_SA_NAME VECTOR_ORIGIN_SERVICE_NAME VECTOR_GATEWAY_SERVICE_NAME \
  VECTOR_ALLOWED_ORIGINS VECTOR_API_KEYS_SECRET \
  VECTOR_BUCKET_SECRET VECTOR_PUBLIC_TILE_BASE_URL DEPLOYMENT_BUCKET_NAME

set_project
set_image_refs
set_runtime_service_account
set_memorystore_endpoint
print_build_state_summary "tiles" "tiles"
log_expected_image_ref "Vector gateway" "${VECTOR_GATEWAY_IMAGE}"

grant_secret_role "${VECTOR_BUCKET_SECRET}" "serviceAccount:${RUNTIME_SA_EMAIL}"
grant_secret_role "${VECTOR_API_KEYS_SECRET}" "serviceAccount:${RUNTIME_SA_EMAIL}"

build_cloud_run_network_args "${VECTOR_ORIGIN_VPC_EGRESS:-private-ranges-only}"
set_common_labels "vectortiles-origin"

deploy_origin_service() {
  local public_url="$1"

  gcloud run deploy "${VECTOR_ORIGIN_SERVICE_NAME}" \
    --image "protomaps/go-pmtiles:v1.22.1" \
    --region "${REGION}" \
    --service-account "${RUNTIME_SA_EMAIL}" \
    --no-allow-unauthenticated \
    --port 8080 \
    --memory "${VECTOR_ORIGIN_MEMORY:-8Gi}" \
    --cpu "${VECTOR_ORIGIN_CPU:-4}" \
    --min-instances "${VECTOR_ORIGIN_MIN_INSTANCES:-0}" \
    --max-instances "${VECTOR_ORIGIN_MAX_INSTANCES:-5}" \
    --execution-environment gen2 \
    --ingress "${VECTOR_ORIGIN_INGRESS:-internal}" \
    --labels "${COMMON_LABELS}" \
    --set-secrets "PMTILES_BUCKET=${VECTOR_BUCKET_SECRET}:latest" \
    --args "serve,.,--bucket=gs://$(gcloud secrets versions access latest --secret "${VECTOR_BUCKET_SECRET}"),--cache-size=${VECTOR_ORIGIN_CACHE_SIZE_MB:-500},--public-url=${public_url}" \
    "${CLOUD_RUN_NETWORK_ARGS[@]}"
}

ORIGIN_PUBLIC_URL="${VECTOR_PUBLIC_TILE_BASE_URL:-AUTO}"
if [[ "${ORIGIN_PUBLIC_URL}" == "AUTO" ]]; then
  ORIGIN_PUBLIC_URL="https://placeholder.invalid"
fi

echo "Deploying private vector tile origin: ${VECTOR_ORIGIN_SERVICE_NAME}"
deploy_origin_service "${ORIGIN_PUBLIC_URL}"

VECTOR_ORIGIN_URL="$(gcloud run services describe "${VECTOR_ORIGIN_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

gcloud run services add-iam-policy-binding "${VECTOR_ORIGIN_SERVICE_NAME}" \
  --region "${REGION}" \
  --member "serviceAccount:${RUNTIME_SA_EMAIL}" \
  --role "roles/run.invoker" >/dev/null

build_cloud_run_network_args "${VECTOR_GATEWAY_VPC_EGRESS:-all-traffic}"
set_common_labels "vectortiles-gateway"

ENV_YAML="$(mktemp)"
trap 'rm -f "${ENV_YAML}"' EXIT
cat > "${ENV_YAML}" <<EOF
ORIGIN_BASE_URL: "${VECTOR_ORIGIN_URL}"
ORIGIN_REQUIRE_ID_TOKEN: "true"
ORIGIN_AUDIENCE: "${VECTOR_ORIGIN_URL}"
ALLOWED_ORIGINS: "${VECTOR_ALLOWED_ORIGINS}"
ALLOWED_REFERER_HOSTS: "${VECTOR_ALLOWED_REFERER_HOSTS:-}"
ENABLE_REQUEST_LOG: "true"
ALLOW_API_KEY_QUERY: "true"
API_KEY_HEADER: "x-api-key"
UPSTREAM_TIMEOUT_SECONDS: "30"
USE_REDIS_KEYS: "${VECTOR_USE_REDIS_KEYS:-false}"
REDIS_URL: "$(build_memorystore_redis_url "${VECTOR_REDIS_DB:-0}")"
REDIS_HOST: "${MEMORYSTORE_HOST}"
REDIS_PORT: "${MEMORYSTORE_PORT}"
REDIS_AUTH_STRING: "${REDIS_AUTH_STRING:-}"
REDIS_DB: "${VECTOR_REDIS_DB:-0}"
REDIS_KEY_PREFIX: "${VECTOR_REDIS_KEY_PREFIX:-active-session:}"
REDIS_LOOKUP_TIMEOUT_SECONDS: "${VECTOR_REDIS_LOOKUP_TIMEOUT_SECONDS:-2}"
EOF

SECRETS_SPEC="API_KEYS_CSV=${VECTOR_API_KEYS_SECRET}:latest"

echo "Deploying public vector tile gateway: ${VECTOR_GATEWAY_SERVICE_NAME}"
gcloud run deploy "${VECTOR_GATEWAY_SERVICE_NAME}" \
  --image "${VECTOR_GATEWAY_IMAGE}" \
  --region "${REGION}" \
  --service-account "${RUNTIME_SA_EMAIL}" \
  --allow-unauthenticated \
  --port 8080 \
  --memory 512Mi \
  --cpu 1 \
  --min-instances "${VECTOR_GATEWAY_MIN_INSTANCES:-0}" \
  --max-instances "${VECTOR_GATEWAY_MAX_INSTANCES:-10}" \
  --execution-environment gen2 \
  --ingress "${VECTOR_GATEWAY_INGRESS:-all}" \
  --labels "${COMMON_LABELS}" \
  --env-vars-file "${ENV_YAML}" \
  --set-secrets "${SECRETS_SPEC}" \
  "${CLOUD_RUN_NETWORK_ARGS[@]}"

VECTOR_GATEWAY_URL="$(gcloud run services describe "${VECTOR_GATEWAY_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

if [[ "${VECTOR_PUBLIC_TILE_BASE_URL:-AUTO}" == "AUTO" ]]; then
  echo "Updating origin public URL to gateway run.app URL"
  deploy_origin_service "${VECTOR_GATEWAY_URL}"
fi

echo "Vector tile deployment complete."
log_cloud_run_service_release "Vector origin" "${VECTOR_ORIGIN_SERVICE_NAME}" "${REGION}" "protomaps/go-pmtiles:v1.22.1"
log_cloud_run_service_release "Vector gateway" "${VECTOR_GATEWAY_SERVICE_NAME}" "${REGION}" "${VECTOR_GATEWAY_IMAGE}"
