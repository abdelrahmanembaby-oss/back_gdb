#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION MEMORYSTORE_INSTANCE WORKER_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME SQL_INSTANCE_NAME SQL_DATABASE_NAME \
  SQL_DATABASE_USER SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET DEPLOYMENT_BUCKET_NAME \
  CELERY_LIGHT_WORKER_POOL_NAME CELERY_BEAT_WORKER_POOL_NAME \
  WORKER_POOL_LIGHT_INSTANCES WORKER_POOL_BEAT_INSTANCES \
  WORKER_POOL_LIGHT_CPU WORKER_POOL_LIGHT_MEMORY \
  WORKER_POOL_BEAT_CPU WORKER_POOL_BEAT_MEMORY \
  CELERY_LIGHT_CONCURRENCY

set_project
set_image_refs
set_runtime_service_account
print_build_state_summary "workers" "workers"
log_expected_image_ref "Celery worker" "${CELERY_IMAGE}"
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env
GCS_SECRET_BINDING="$(optional_secret_binding "GCS_SERVICE_ACCOUNT_JSON" "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}")"
INTERNAL_TASK_UPDATE_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}")"

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}"' EXIT

gcloud secrets versions access latest --secret "${WORKER_ENV_SECRET}" > "${TMP_ENV_FILE}"
# Load optional values from the synced worker env so they can be re-injected safely
# after runtime-managed keys are normalized below.
set -a
# shellcheck disable=SC1090
source "${TMP_ENV_FILE}"
set +a
remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS" \
  "GCS_SERVICE_ACCOUNT_JSON" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL" \
  "BATCH_RUNNER_IMAGE_URI" \
  "GCP_PROJECT_ID" \
  "GCP_REGION" \
  "INTERNAL_TASK_UPDATE_TOKEN" \
  "POSTGRES_HOST" \
  "POSTGRES_PORT" \
  "POSTGRES_DB" \
  "POSTGRES_USER" \
  "POSTGRES_PASSWORD" \
  "POSTGRES_URL" \
  "REDIS_HOST" \
  "REDIS_PORT" \
  "REDIS_URL" \
  "CELERY_BROKER_URL" \
  "CELERY_RESULT_BACKEND" \
  "API_BASE_URL" \
  "GCS_BUCKET" \
  "GCS_HMAC_ACCESS_KEY" \
  "GCS_HMAC_SECRET_KEY"
append_runtime_env "${TMP_ENV_FILE}" \
  "GCP_PROJECT_ID=${PROJECT_ID}" \
  "GCP_REGION=${REGION}" \
  "BATCH_JOB_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "BATCH_RUNNER_IMAGE_URI=${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/${RUNNER_IMAGE_NAME:-${APP_NAME}-runner}:${RUNNER_IMAGE_TAG:-latest}" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "REDIS_URL=${REDIS_URL}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "POSTGRES_HOST=${SQL_PRIVATE_IP}" \
  "POSTGRES_PORT=${POSTGRES_PORT}" \
  "POSTGRES_DB=${SQL_DATABASE_NAME}" \
  "POSTGRES_USER=${SQL_DATABASE_USER}" \
  "POSTGRES_PASSWORD=${SQL_DB_PASSWORD}" \
  "POSTGRES_URL=${POSTGRES_URL}" \
  "INTERNAL_TASK_UPDATE_TOKEN=${INTERNAL_TASK_UPDATE_TOKEN_VALUE}" \
  "SQL_INSTANCE_CONNECTION_NAME=${SQL_CONNECTION_NAME}" \
  "API_BASE_URL=${API_PUBLIC_BASE_URL:-${API_BASE_URL:-}}" \
  "GCS_BUCKET=${DEPLOYMENT_BUCKET_NAME}" \
  "GCS_HMAC_ACCESS_KEY=${GCS_HMAC_ACCESS_KEY:-}" \
  "GCS_HMAC_SECRET_KEY=${GCS_HMAC_SECRET_KEY:-}"

deploy_pool() {
  local pool_name="$1"
  local component="$2"
  local cpu="$3"
  local memory="$4"
  local instances="$5"
  local vpc_egress="$6"
  shift 6
  local args_csv

  args_csv="$(join_csv "$@")"
  build_cloud_run_network_args "${vpc_egress}"
  set_common_labels "${component}"

  echo "Deploying Cloud Run worker pool: ${pool_name}"
  DEPLOY_CMD=(
    gcloud beta run worker-pools deploy "${pool_name}"
    --image "${CELERY_IMAGE}" \
    --region "${REGION}" \
    --service-account "${RUNTIME_SA_EMAIL}" \
    --cpu "${cpu}" \
    --memory "${memory}" \
    --instances "${instances}" \
    --labels "${COMMON_LABELS}" \
    --env-vars-file "${TMP_ENV_FILE}" \
    --command="/app/.venv/bin/celery" \
    --args="${args_csv}"
  )
  DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

  if [[ -n "${GCS_SECRET_BINDING}" ]]; then
    DEPLOY_CMD+=(--update-secrets "${GCS_SECRET_BINDING}")
  fi

  "${DEPLOY_CMD[@]}"
  log_worker_pool_release "${component}" "${pool_name}" "${REGION}" "${CELERY_IMAGE}"
}

deploy_pool \
  "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "celery-light" \
  "${WORKER_POOL_LIGHT_CPU}" \
  "${WORKER_POOL_LIGHT_MEMORY}" \
  "${WORKER_POOL_LIGHT_INSTANCES}" \
  "${WORKER_POOL_VPC_EGRESS:-private-ranges-only}" \
  -A app.core.celery.celery_app worker -E -Q light -n celery-light@%h \
  "--concurrency=${CELERY_LIGHT_CONCURRENCY}" --loglevel=info

if is_true "${ENABLE_CELERY_HEAVY_POOL:-false}"; then
  require_vars \
    CELERY_HEAVY_WORKER_POOL_NAME \
    WORKER_POOL_HEAVY_INSTANCES \
    WORKER_POOL_HEAVY_CPU \
    WORKER_POOL_HEAVY_MEMORY \
    CELERY_HEAVY_CONCURRENCY

  deploy_pool \
    "${CELERY_HEAVY_WORKER_POOL_NAME}" \
    "celery-heavy" \
    "${WORKER_POOL_HEAVY_CPU}" \
    "${WORKER_POOL_HEAVY_MEMORY}" \
    "${WORKER_POOL_HEAVY_INSTANCES}" \
    "${WORKER_POOL_VPC_EGRESS:-private-ranges-only}" \
    -A app.core.celery.celery_app worker -E -Q heavy -n celery-heavy@%h \
    "--concurrency=${CELERY_HEAVY_CONCURRENCY}" --loglevel=info
else
  echo "Skipping celery-heavy worker pool deployment; celery-light will consume both light and heavy queues."
  if [[ -n "${CELERY_HEAVY_WORKER_POOL_NAME:-}" ]] && \
    resource_exists gcloud beta run worker-pools describe "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}"; then
    echo "Deleting existing celery-heavy worker pool: ${CELERY_HEAVY_WORKER_POOL_NAME}"
    gcloud beta run worker-pools delete "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}" --quiet
  fi
fi

deploy_pool \
  "${CELERY_BEAT_WORKER_POOL_NAME}" \
  "celery-beat" \
  "${WORKER_POOL_BEAT_CPU}" \
  "${WORKER_POOL_BEAT_MEMORY}" \
  "${WORKER_POOL_BEAT_INSTANCES}" \
  "${WORKER_POOL_VPC_EGRESS:-private-ranges-only}" \
  -A app.core.celery.celery_app beat --loglevel=info --pidfile=/app/celery/beat.pid

echo "Worker pool deployment complete."
