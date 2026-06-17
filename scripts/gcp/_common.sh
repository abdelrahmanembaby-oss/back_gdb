#!/usr/bin/env bash

load_config() {
  local config_file="${1:-}"

  if [[ -z "${config_file}" || ! -f "${config_file}" ]]; then
    echo "Config file not found: ${config_file}"
    exit 1
  fi

  # shellcheck disable=SC1090
  source "${config_file}"
}

require_vars() {
  local missing=0
  local var

  for var in "$@"; do
    if [[ -z "${!var:-}" ]]; then
      echo "Missing required config value: ${var}"
      missing=1
    fi
  done

  if [[ "${missing}" -ne 0 ]]; then
    exit 1
  fi
}

set_project() {
  gcloud config set project "${PROJECT_ID}" >/dev/null
}

set_runtime_service_account() {
  RUNTIME_SA_EMAIL="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
}

set_deployer_service_account() {
  DEPLOYER_SA_EMAIL="${DEPLOYER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
}

set_image_refs() {
  API_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/fastapi:${IMAGE_TAG}"
  CELERY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/celery:${IMAGE_TAG}"
  FLOWER_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/flower:${IMAGE_TAG}"
  WEB_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/frontend:${IMAGE_TAG}"
}

set_memorystore_endpoint() {
  MEMORYSTORE_HOST="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(host)')"
  MEMORYSTORE_PORT="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(port)')"
}

set_redis_urls() {
  if [[ -n "${REDIS_AUTH_STRING:-}" ]]; then
    REDIS_PREFIX="redis://:${REDIS_AUTH_STRING}@"
  else
    REDIS_PREFIX="redis://"
  fi

  CELERY_BROKER_URL="${REDIS_PREFIX}${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}/0"
  CELERY_RESULT_BACKEND="${REDIS_PREFIX}${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}/1"
}

set_cloudsql_refs() {
  SQL_CONNECTION_NAME="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(connectionName)')"
  SQL_PRIVATE_IP="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(ipAddresses[0].ipAddress)')"
  SQL_DB_PASSWORD="$(gcloud secrets versions access latest --secret "${SQL_DB_PASSWORD_SECRET}")"
}

urlencode() {
  python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

set_postgres_env() {
  local encoded_password

  encoded_password="$(urlencode "${SQL_DB_PASSWORD}")"
  POSTGRES_PORT="${SQL_DATABASE_PORT:-5432}"
  POSTGRES_URL="postgresql://${SQL_DATABASE_USER}:${encoded_password}@${SQL_PRIVATE_IP}:${POSTGRES_PORT}/${SQL_DATABASE_NAME}"
}

ensure_secret_exists() {
  local secret_name="${1}"
  local placeholder="${2:-PLACEHOLDER=change-me}"

  if ! gcloud secrets describe "${secret_name}" >/dev/null 2>&1; then
    printf '%s\n' "${placeholder}" | gcloud secrets create "${secret_name}" --data-file=-
  fi
}

ensure_service_networking() {
  if ! gcloud compute addresses describe "${SQL_PRIVATE_RANGE_NAME}" --global >/dev/null 2>&1; then
    gcloud compute addresses create "${SQL_PRIVATE_RANGE_NAME}" \
      --global \
      --purpose VPC_PEERING \
      --prefix-length "${SQL_PRIVATE_RANGE_PREFIX_LENGTH}" \
      --network "${NETWORK}"
  fi

  if ! gcloud services vpc-peerings list \
    --network "${NETWORK}" \
    --service servicenetworking.googleapis.com \
    --format='value(peering)' | grep -q .; then
    gcloud services vpc-peerings connect \
      --service servicenetworking.googleapis.com \
      --network "${NETWORK}" \
      --ranges "${SQL_PRIVATE_RANGE_NAME}"
  fi
}

append_runtime_env() {
  local env_file="${1}"
  shift
  local line
  local key

  touch "${env_file}"

  for line in "$@"; do
    key="${line%%=*}"
    if [[ -n "${key}" ]]; then
      grep -v "^${key}=" "${env_file}" > "${env_file}.tmp" || true
      mv "${env_file}.tmp" "${env_file}"
    fi
    printf '%s\n' "${line}" >> "${env_file}"
  done
}

remove_env_keys() {
  local env_file="${1}"
  shift
  local key

  touch "${env_file}"

  for key in "$@"; do
    grep -v "^${key}=" "${env_file}" > "${env_file}.tmp" || true
    mv "${env_file}.tmp" "${env_file}"
  done
}

join_csv() {
  local IFS=","
  printf '%s' "$*"
}
