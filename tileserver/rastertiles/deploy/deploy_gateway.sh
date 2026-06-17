#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?PROJECT_ID is required}"
REGION="${REGION:?REGION is required}"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT:?SERVICE_ACCOUNT is required}"
NETWORK="${NETWORK:?NETWORK is required}"
SUBNET="${SUBNET:?SUBNET is required}"
GATEWAY_SERVICE_NAME="${GATEWAY_SERVICE_NAME:-rtiles-gateway}"
GATEWAY_IMAGE="${GATEWAY_IMAGE:-${REGION}-docker.pkg.dev/${PROJECT_ID}/rtiles/gateway:latest}"
CORS_ALLOWED_ORIGINS="${CORS_ALLOWED_ORIGINS:-https://dev.main.com,http://localhost:5173}"
ALLOWED_REFERER_HOSTS="${ALLOWED_REFERER_HOSTS:-}"
ENFORCE_WEB_ORIGIN="${ENFORCE_WEB_ORIGIN:-false}"
GATEWAY_VPC_EGRESS="${GATEWAY_VPC_EGRESS:-all-traffic}"
GATEWAY_INGRESS="${GATEWAY_INGRESS:-all}"
USE_REDIS_KEYS="${USE_REDIS_KEYS:-false}"
REDIS_URL="${REDIS_URL:-}"
REDIS_HOST="${REDIS_HOST:-}"
REDIS_PORT="${REDIS_PORT:-6379}"
REDIS_AUTH_STRING="${REDIS_AUTH_STRING:-}"
REDIS_DB="${REDIS_DB:-0}"
REDIS_KEY_PREFIX="${REDIS_KEY_PREFIX:-active-session:}"
REDIS_LOOKUP_TIMEOUT_SECONDS="${REDIS_LOOKUP_TIMEOUT_SECONDS:-2}"

# Existing secret names (change if your secret names differ).
API_KEYS_SECRET="${API_KEYS_SECRET:-rtiles-gateway-api-keys-csv}"
ORIGIN_URL_SECRET="${ORIGIN_URL_SECRET:-rtiles-origin-url}"
GATEWAY_DEBUG_SECRET="${GATEWAY_DEBUG_SECRET:-rtiles-gateway-debug-perf-enabled}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TILESERVER_ROOT="$(cd "${REPO_ROOT}/.." && pwd)"

echo "Building gateway image: ${GATEWAY_IMAGE}"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args:
      - build
      - -f
      - rastertiles/gateway_service/Dockerfile
      - -t
      - ${GATEWAY_IMAGE}
      - .
images:
  - ${GATEWAY_IMAGE}
EOF
gcloud builds submit "${TILESERVER_ROOT}" \
  --project "${PROJECT_ID}" \
  --config "${BUILD_CONFIG}"
rm -f "${BUILD_CONFIG}"

echo "Deploying public gateway service: ${GATEWAY_SERVICE_NAME}"
gcloud run deploy "${GATEWAY_SERVICE_NAME}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --image "${GATEWAY_IMAGE}" \
  --service-account "${SERVICE_ACCOUNT}" \
  --port 8080 \
  --cpu 1 \
  --memory 512Mi \
  --concurrency 300 \
  --min-instances 1 \
  --max-instances 50 \
  --timeout 60 \
  --allow-unauthenticated \
  --network "${NETWORK}" \
  --subnet "${SUBNET}" \
  --vpc-egress "${GATEWAY_VPC_EGRESS}" \
  --ingress "${GATEWAY_INGRESS}" \
  --set-secrets "API_KEYS_CSV=${API_KEYS_SECRET}:latest,ORIGIN_BASE_URL=${ORIGIN_URL_SECRET}:latest,DEBUG_PERF_ENABLED=${GATEWAY_DEBUG_SECRET}:latest" \
  --set-env-vars "^|^ORIGIN_REQUIRE_ID_TOKEN=true|ALLOW_API_KEY_QUERY=true|API_KEY_HEADER=x-api-key|ORIGIN_TIMEOUT_SECONDS=30|CORS_ALLOWED_ORIGINS=${CORS_ALLOWED_ORIGINS}|ALLOWED_REFERER_HOSTS=${ALLOWED_REFERER_HOSTS}|ENFORCE_WEB_ORIGIN=${ENFORCE_WEB_ORIGIN}|USE_REDIS_KEYS=${USE_REDIS_KEYS}|REDIS_URL=${REDIS_URL}|REDIS_HOST=${REDIS_HOST}|REDIS_PORT=${REDIS_PORT}|REDIS_AUTH_STRING=${REDIS_AUTH_STRING}|REDIS_DB=${REDIS_DB}|REDIS_KEY_PREFIX=${REDIS_KEY_PREFIX}|REDIS_LOOKUP_TIMEOUT_SECONDS=${REDIS_LOOKUP_TIMEOUT_SECONDS}"

echo "Gateway deployment complete."
