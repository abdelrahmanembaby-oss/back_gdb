#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION NETWORK SUBNET MEMORYSTORE_INSTANCE WORKER_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME SQL_INSTANCE_NAME SQL_DATABASE_NAME \
  SQL_DATABASE_USER SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET \
  CELERY_LIGHT_WORKER_POOL_NAME CELERY_HEAVY_WORKER_POOL_NAME CELERY_BEAT_WORKER_POOL_NAME \
  WORKER_POOL_LIGHT_INSTANCES WORKER_POOL_HEAVY_INSTANCES WORKER_POOL_BEAT_INSTANCES \
  WORKER_POOL_LIGHT_CPU WORKER_POOL_LIGHT_MEMORY WORKER_POOL_HEAVY_CPU \
  WORKER_POOL_HEAVY_MEMORY WORKER_POOL_BEAT_CPU WORKER_POOL_BEAT_MEMORY \
  CELERY_LIGHT_CONCURRENCY CELERY_HEAVY_CONCURRENCY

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

gcloud secrets versions access latest --secret "${WORKER_ENV_SECRET}" > "${TMP_ENV_FILE}"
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

deploy_pool() {
  local pool_name="$1"
  local cpu="$2"
  local memory="$3"
  local instances="$4"
  shift 4
  local args_csv

  args_csv="$(join_csv "$@")"

  echo "Deploying Cloud Run worker pool: ${pool_name}"
  gcloud beta run worker-pools deploy "${pool_name}" \
    --image "${CELERY_IMAGE}" \
    --region "${REGION}" \
    --service-account "${RUNTIME_SA_EMAIL}" \
    --cpu "${cpu}" \
    --memory "${memory}" \
    --instances "${instances}" \
    --network "${NETWORK}" \
    --subnet "${SUBNET}" \
    --vpc-egress "${WORKER_POOL_VPC_EGRESS:-private-ranges-only}" \
    --env-vars-file "${TMP_ENV_FILE}" \
    --command="/app/.venv/bin/celery" \
    --args="${args_csv}"
}

deploy_pool \
  "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "${WORKER_POOL_LIGHT_CPU}" \
  "${WORKER_POOL_LIGHT_MEMORY}" \
  "${WORKER_POOL_LIGHT_INSTANCES}" \
  -A app.core.celery.celery_app worker -Q light -n celery-light@%h \
  "--concurrency=${CELERY_LIGHT_CONCURRENCY}" --loglevel=info

deploy_pool \
  "${CELERY_HEAVY_WORKER_POOL_NAME}" \
  "${WORKER_POOL_HEAVY_CPU}" \
  "${WORKER_POOL_HEAVY_MEMORY}" \
  "${WORKER_POOL_HEAVY_INSTANCES}" \
  -A app.core.celery.celery_app worker -Q heavy -n celery-heavy@%h \
  "--concurrency=${CELERY_HEAVY_CONCURRENCY}" --loglevel=info

deploy_pool \
  "${CELERY_BEAT_WORKER_POOL_NAME}" \
  "${WORKER_POOL_BEAT_CPU}" \
  "${WORKER_POOL_BEAT_MEMORY}" \
  "${WORKER_POOL_BEAT_INSTANCES}" \
  -A app.core.celery.celery_app beat --loglevel=info --pidfile=/app/celery/beat.pid

echo "Worker pool deployment complete."
