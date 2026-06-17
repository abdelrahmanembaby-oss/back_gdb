#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION NETWORK SUBNET MEMORYSTORE_INSTANCE APP_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUN_SERVICE_NAME RUN_MIN_INSTANCES RUN_MAX_INSTANCES \
  RUN_CPU RUN_MEMORY RUN_CONCURRENCY RUN_TIMEOUT RUNTIME_SA_NAME \
  SQL_INSTANCE_NAME SQL_DATABASE_NAME SQL_DATABASE_USER SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET

set_project
set_image_refs
set_runtime_service_account
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}"' EXIT

gcloud secrets versions access latest --secret "${APP_ENV_SECRET}" > "${TMP_ENV_FILE}"
remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS"
append_runtime_env "${TMP_ENV_FILE}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "POSTGRES_HOST=${SQL_PRIVATE_IP}" \
  "POSTGRES_PORT=${POSTGRES_PORT}" \
  "POSTGRES_DB=${SQL_DATABASE_NAME}" \
  "POSTGRES_USER=${SQL_DATABASE_USER}" \
  "POSTGRES_PASSWORD=${SQL_DB_PASSWORD}" \
  "POSTGRES_URL=${POSTGRES_URL}" \
  "SQL_INSTANCE_CONNECTION_NAME=${SQL_CONNECTION_NAME}"

DEPLOY_CMD=(
  gcloud run deploy "${RUN_SERVICE_NAME}"
  --image "${API_IMAGE}"
  --region "${REGION}"
  --platform managed
  --port "8000"
  --service-account "${RUNTIME_SA_EMAIL}"
  --cpu "${RUN_CPU}"
  --memory "${RUN_MEMORY}"
  --concurrency "${RUN_CONCURRENCY}"
  --timeout "${RUN_TIMEOUT}"
  --min-instances "${RUN_MIN_INSTANCES}"
  --max-instances "${RUN_MAX_INSTANCES}"
  --network "${NETWORK}"
  --subnet "${SUBNET}"
  --vpc-egress "${RUN_VPC_EGRESS:-private-ranges-only}"
  --ingress "${RUN_INGRESS:-all}"
  --env-vars-file "${TMP_ENV_FILE}"
)

if [[ "${ALLOW_UNAUTHENTICATED:-true}" == "true" ]]; then
  DEPLOY_CMD+=(--allow-unauthenticated)
else
  DEPLOY_CMD+=(--no-allow-unauthenticated)
fi

echo "Deploying Cloud Run service: ${RUN_SERVICE_NAME}"
"${DEPLOY_CMD[@]}"

RUN_SERVICE_URL="$(gcloud run services describe "${RUN_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

echo "Cloud Run deployment complete."
echo "Service URL: ${RUN_SERVICE_URL}"
echo "Redis endpoint in use: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP in use: ${SQL_PRIVATE_IP}"
