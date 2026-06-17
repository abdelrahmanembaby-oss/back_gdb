#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GCP_SCRIPT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck disable=SC1091
source "${GCP_SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${GCP_SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION APP_ENV_SECRET RUNTIME_SA_NAME \
  MEMORYSTORE_INSTANCE SQL_INSTANCE_NAME SQL_DATABASE_NAME SQL_DATABASE_USER \
  SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET \
  DEPLOYMENT_BUCKET_NAME ARTIFACT_REPO

set_project
set_runtime_service_account
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env
set_common_labels "admin-job"
build_cloud_run_network_args "${ADMIN_JOB_VPC_EGRESS:-private-ranges-only}"

RUNNER_IMAGE_NAME="${RUNNER_IMAGE_NAME:-${APP_NAME}-runner}"
RUNNER_IMAGE_TAG="${RUNNER_IMAGE_TAG:-latest}"
RUNNER_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/${RUNNER_IMAGE_NAME}:${RUNNER_IMAGE_TAG}"
ADMIN_JOB_NAME="${ADMIN_JOB_NAME:-${RESOURCE_PREFIX}-admin-job}"
ADMIN_JOB_CPU="${ADMIN_JOB_CPU:-1}"
ADMIN_JOB_MEMORY="${ADMIN_JOB_MEMORY:-1Gi}"
ADMIN_JOB_TIMEOUT="${ADMIN_JOB_TIMEOUT:-900s}"
ADMIN_JOB_MAX_RETRIES="${ADMIN_JOB_MAX_RETRIES:-1}"
ADMIN_JOB_TASKS="${ADMIN_JOB_TASKS:-1}"
ADMIN_JOB_PARALLELISM="${ADMIN_JOB_PARALLELISM:-1}"
ADMIN_JOB_COMMAND="${ADMIN_JOB_COMMAND:-/app/scripts/bootstrap/admin_entrypoint.sh}"

if [[ -z "$(resolve_artifact_digest "${RUNNER_IMAGE}")" ]]; then
  echo "Runner image not found in Artifact Registry: ${RUNNER_IMAGE}"
  echo "Build it first with:"
  echo "  bash deploy/scripts/gcp/17_build_and_deploy_cloud_run_jobs.sh ${ENVIRONMENT}"
  exit 1
fi

GCS_SECRET_BINDING="$(optional_secret_binding "GCS_SERVICE_ACCOUNT_JSON" "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}")"
INTERNAL_TASK_UPDATE_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}")"

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}"' EXIT

gcloud secrets versions access latest --secret "${APP_ENV_SECRET}" > "${TMP_ENV_FILE}"

remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS" \
  "GCS_SERVICE_ACCOUNT_JSON" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL" \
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
  "SQL_INSTANCE_CONNECTION_NAME" \
  "GCS_BUCKET"

append_runtime_env "${TMP_ENV_FILE}" \
  "GCP_PROJECT_ID=${PROJECT_ID}" \
  "GCP_REGION=${REGION}" \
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
  "GCS_BUCKET=${DEPLOYMENT_BUCKET_NAME}"

if [[ -n "${GCS_HMAC_ACCESS_KEY:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "GCS_HMAC_ACCESS_KEY=${GCS_HMAC_ACCESS_KEY}"
fi

if [[ -n "${GCS_HMAC_SECRET_KEY:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "GCS_HMAC_SECRET_KEY=${GCS_HMAC_SECRET_KEY}"
fi

if [[ -n "${ADMIN_EMAIL:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "ADMIN_EMAIL=${ADMIN_EMAIL}"
fi

if [[ -n "${ADMIN_PASSWORD:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "ADMIN_PASSWORD=${ADMIN_PASSWORD}"
fi

if [[ -n "${ADMIN_FIRST_NAME:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "ADMIN_FIRST_NAME=${ADMIN_FIRST_NAME}"
fi

if [[ -n "${ADMIN_LAST_NAME:-}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" "ADMIN_LAST_NAME=${ADMIN_LAST_NAME}"
fi

echo "Deploying Cloud Run admin job: ${ADMIN_JOB_NAME}"
echo "Runner image: ${RUNNER_IMAGE}"
echo "Environment: ${ENVIRONMENT}"
echo "Project: ${PROJECT_ID}"
echo "Region: ${REGION}"

DEPLOY_CMD=(
  gcloud run jobs deploy "${ADMIN_JOB_NAME}"
  --project "${PROJECT_ID}"
  --region "${REGION}"
  --image "${RUNNER_IMAGE}"
  --service-account "${RUNTIME_SA_EMAIL}"
  --cpu "${ADMIN_JOB_CPU}"
  --memory "${ADMIN_JOB_MEMORY}"
  --tasks "${ADMIN_JOB_TASKS}"
  --parallelism "${ADMIN_JOB_PARALLELISM}"
  --max-retries "${ADMIN_JOB_MAX_RETRIES}"
  --task-timeout "${ADMIN_JOB_TIMEOUT}"
  --labels "${COMMON_LABELS}"
  --env-vars-file "${TMP_ENV_FILE}"
  --command "${ADMIN_JOB_COMMAND}"
)
DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

if [[ -n "${GCS_SECRET_BINDING}" ]]; then
  DEPLOY_CMD+=(--set-secrets "${GCS_SECRET_BINDING}")
else
  DEPLOY_CMD+=(--clear-secrets)
fi

"${DEPLOY_CMD[@]}"

echo "Admin job deployment complete."
echo "Inspect command: gcloud run jobs describe ${ADMIN_JOB_NAME} --project ${PROJECT_ID} --region ${REGION}"
