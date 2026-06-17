#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
CLOUD_BUILD_CONFIG="${SCRIPT_DIR}/cloudbuild.runner.latest.yaml"
CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

TIERS=(
    "cloudrun-xs:1:2Gi"
    "cloudrun-s:2:4Gi"
    "cloudrun-m:4:8Gi"
    "cloudrun-l:4:16Gi"
    "cloudrun-xl:6:24Gi"
    "cloudrun-xxl:8:32Gi"
)

normalize_runner_app_env() {
  case "$(to_lower "${1:-}")" in
    prod|production)
      echo "production"
      ;;
    preprod|preproduction)
      echo "preproduction"
      ;;
    dev|development)
      echo "development"
      ;;
    *)
      echo "$(to_lower "${1:-development}")"
      ;;
  esac
}

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME PROJECT_ID REGION ARTIFACT_REPO MEMORYSTORE_INSTANCE \
  WORKER_ENV_SECRET RUNTIME_SA_NAME SQL_INSTANCE_NAME SQL_DATABASE_NAME \
  SQL_DATABASE_USER SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET \
  INTERNAL_TASK_UPDATE_TOKEN_SECRET DEPLOYMENT_BUCKET_NAME

RUNNER_IMAGE_NAME="${RUNNER_IMAGE_NAME:-${APP_NAME}-runner}"
RUNNER_DOCKERFILE="${RUNNER_DOCKERFILE:-Dockerfile.cloudrun}"
RUNNER_IMAGE_TAG="${RUNNER_IMAGE_TAG:-latest}"
RUNNER_JOB_TIMEOUT="${RUNNER_JOB_TIMEOUT:-14400s}"
RUNNER_JOB_MAX_RETRIES="${RUNNER_JOB_MAX_RETRIES:-0}"
RUNNER_JOB_TASKS="${RUNNER_JOB_TASKS:-1}"
RUNNER_JOB_PARALLELISM="${RUNNER_JOB_PARALLELISM:-1}"
RUNNER_JOB_VPC_EGRESS="${RUNNER_JOB_VPC_EGRESS:-${WORKER_POOL_VPC_EGRESS:-private-ranges-only}}"

if [[ "${RUNNER_IMAGE_TAG}" != "latest" ]]; then
  echo "This script only supports RUNNER_IMAGE_TAG=latest."
  echo "Resolved RUNNER_IMAGE_TAG=${RUNNER_IMAGE_TAG}"
  exit 1
fi

set_project
set_runtime_service_account
if [[ -n "${DEPLOYER_SA_NAME:-}" ]]; then
  set_deployer_service_account
fi

RUNNER_IMAGE_PATH="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/${RUNNER_IMAGE_NAME}"
RUNNER_IMAGE="${RUNNER_IMAGE_PATH}:${RUNNER_IMAGE_TAG}"
GCS_SECRET_BINDING="$(optional_secret_binding "GCS_SERVICE_ACCOUNT_JSON" "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}")"

set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env

INTERNAL_TASK_UPDATE_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}")"

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}"' EXIT

gcloud secrets versions access latest --secret "${WORKER_ENV_SECRET}" > "${TMP_ENV_FILE}"
set -a
# shellcheck disable=SC1090
source "${TMP_ENV_FILE}"
set +a

RUNNER_JOB_APP_ENV="$(normalize_runner_app_env "${RUNNER_JOB_APP_ENV:-${APP_ENV:-${ENVIRONMENT:-development}}}")"
RUNNER_JOB_PREFIX="${RUNNER_JOB_PREFIX:-$(to_lower "${APP_NAME}")-job-${RUNNER_JOB_APP_ENV}}"

remove_env_keys "${TMP_ENV_FILE}" \
  "APP_ENV" \
  "CLOUD_RUN_JOB_PREFIX" \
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
  "GCS_BUCKET" \
  "GCS_HMAC_ACCESS_KEY" \
  "GCS_HMAC_SECRET_KEY"

append_runtime_env "${TMP_ENV_FILE}" \
  "APP_ENV=${RUNNER_JOB_APP_ENV}" \
  "CLOUD_RUN_JOB_PREFIX=${RUNNER_JOB_PREFIX}" \
  "GCP_PROJECT_ID=${PROJECT_ID}" \
  "GCP_REGION=${REGION}" \
  "BATCH_RUNNER_IMAGE_URI=${RUNNER_IMAGE}" \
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
  "GCS_BUCKET=${DEPLOYMENT_BUCKET_NAME}" \
  "GCS_HMAC_ACCESS_KEY=${GCS_HMAC_ACCESS_KEY:-}" \
  "GCS_HMAC_SECRET_KEY=${GCS_HMAC_SECRET_KEY:-}"

ensure_runner_job_runtime_permissions() {
  echo "Ensuring runtime service account can execute Cloud Run jobs with overrides..."
  grant_project_role "serviceAccount:${RUNTIME_SA_EMAIL}" "roles/run.jobsExecutorWithOverrides"
}

build_runner_image() {
  local build_cmd=(
    gcloud builds submit "${REPO_ROOT}"
    --region "${REGION}"
    --config "${CLOUD_BUILD_CONFIG}"
    --substitutions "_IMAGE_PATH=${RUNNER_IMAGE_PATH},_DOCKERFILE=${RUNNER_DOCKERFILE}"
  )

  echo "Building Cloud Run runner image: ${RUNNER_IMAGE}"
  echo "Artifact Registry repo: ${ARTIFACT_REPO}"
  "${build_cmd[@]}"
  log_expected_image_ref "Cloud Run runner" "${RUNNER_IMAGE}"
}

deploy_runner_job() {
  local tier_spec="$1"
  local tier_name cpu memory memory_value_mib job_name tier_env_file_base tier_env_file

  IFS=":" read -r tier_name cpu memory <<< "${tier_spec}"
  memory_value_mib=$(( ${memory%Gi} * 1024 ))
  job_name="${RUNNER_JOB_PREFIX}-${tier_name}"
  tier_env_file_base="$(mktemp)"
  tier_env_file="${tier_env_file_base}.env"
  mv "${tier_env_file_base}" "${tier_env_file}"
  cp "${TMP_ENV_FILE}" "${tier_env_file}"

  build_cloud_run_network_args "${RUNNER_JOB_VPC_EGRESS}"
  set_common_labels "cloud-job-${tier_name}"
  append_runtime_env "${tier_env_file}" \
    "APP_ENV=${RUNNER_JOB_APP_ENV}" \
    "CLOUD_RUN_JOB_PREFIX=${RUNNER_JOB_PREFIX}" \
    "GRIIDAI_COMPUTE_CPU=${cpu}" \
    "GRIIDAI_COMPUTE_MEM_MIB=${memory_value_mib}"

  DEPLOY_CMD=(
    gcloud run jobs deploy "${job_name}"
    --project "${PROJECT_ID}"
    --region "${REGION}"
    --image "${RUNNER_IMAGE}"
    --service-account "${RUNTIME_SA_EMAIL}"
    --cpu "${cpu}"
    --memory "${memory}"
    --tasks "${RUNNER_JOB_TASKS}"
    --parallelism "${RUNNER_JOB_PARALLELISM}"
    --max-retries "${RUNNER_JOB_MAX_RETRIES}"
    --task-timeout "${RUNNER_JOB_TIMEOUT}"
    --labels "${COMMON_LABELS}"
    --env-vars-file "${tier_env_file}"
  )
  DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

  if [[ -n "${GCS_SECRET_BINDING}" ]]; then
    DEPLOY_CMD+=(--set-secrets "${GCS_SECRET_BINDING}")
  else
    DEPLOY_CMD+=(--clear-secrets)
  fi

  echo "Deploying Cloud Run job template: ${job_name} (cpu=${cpu}, memory=${memory})"
  "${DEPLOY_CMD[@]}"
  rm -f "${tier_env_file}"

  echo "Cloud Run job template ready: ${job_name}"
  echo "Inspect command: gcloud run jobs describe ${job_name} --project ${PROJECT_ID} --region ${REGION}"
}

echo "Cloud Run runner job deployment"
echo "Config file: ${CONFIG_FILE}"
echo "Project: ${PROJECT_ID}"
echo "Region: ${REGION}"
echo "Runner image path: ${RUNNER_IMAGE_PATH}"
echo "Runner image tag: ${RUNNER_IMAGE_TAG}"
echo "Runner job app env: ${RUNNER_JOB_APP_ENV}"
echo "Runner job prefix: ${RUNNER_JOB_PREFIX}"

ensure_runner_job_runtime_permissions
build_runner_image

for tier in "${TIERS[@]}"; do
  deploy_runner_job "${tier}"
done

echo "Runner image build and Cloud Run job template creation complete."
echo "Created 14 job templates with prefix ${RUNNER_JOB_PREFIX}."
