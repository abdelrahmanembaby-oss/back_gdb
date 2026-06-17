#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION NETWORK SUBNET MEMORYSTORE_INSTANCE WORKER_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME FLOWER_SERVICE_NAME FLOWER_RUN_MIN_INSTANCES \
  FLOWER_RUN_MAX_INSTANCES FLOWER_RUN_CPU FLOWER_RUN_MEMORY FLOWER_RUN_CONCURRENCY \
  FLOWER_RUN_TIMEOUT

set_project
set_image_refs
set_runtime_service_account
set_memorystore_endpoint
set_redis_urls

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}"' EXIT

gcloud secrets versions access latest --secret "${WORKER_ENV_SECRET}" > "${TMP_ENV_FILE}"
remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS"
append_runtime_env "${TMP_ENV_FILE}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "FLOWER_BASIC_AUTH=${FLOWER_BASIC_AUTH:-admin:change-me}"

DEPLOY_CMD=(
  gcloud run deploy "${FLOWER_SERVICE_NAME}"
  --image "${FLOWER_IMAGE}"
  --region "${REGION}"
  --platform managed
  --port "5555"
  --service-account "${RUNTIME_SA_EMAIL}"
  --cpu "${FLOWER_RUN_CPU}"
  --memory "${FLOWER_RUN_MEMORY}"
  --concurrency "${FLOWER_RUN_CONCURRENCY}"
  --timeout "${FLOWER_RUN_TIMEOUT}"
  --min-instances "${FLOWER_RUN_MIN_INSTANCES}"
  --max-instances "${FLOWER_RUN_MAX_INSTANCES}"
  --network "${NETWORK}"
  --subnet "${SUBNET}"
  --vpc-egress "${FLOWER_VPC_EGRESS:-private-ranges-only}"
  --env-vars-file "${TMP_ENV_FILE}"
  --ingress "${FLOWER_INGRESS:-all}"
)

if [[ "${FLOWER_ALLOW_UNAUTHENTICATED:-false}" == "true" ]]; then
  DEPLOY_CMD+=(--allow-unauthenticated)
else
  DEPLOY_CMD+=(--no-allow-unauthenticated)
fi

if [[ "${FLOWER_SESSION_AFFINITY:-true}" == "true" ]]; then
  DEPLOY_CMD+=(--session-affinity)
else
  DEPLOY_CMD+=(--no-session-affinity)
fi

echo "Deploying Flower Cloud Run service: ${FLOWER_SERVICE_NAME}"
"${DEPLOY_CMD[@]}"

FLOWER_SERVICE_URL="$(gcloud run services describe "${FLOWER_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

echo "Flower deployment complete."
echo "Service URL: ${FLOWER_SERVICE_URL}"
