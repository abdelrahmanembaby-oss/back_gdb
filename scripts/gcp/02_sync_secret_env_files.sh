#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -lt 3 ]]; then
  echo "Usage: $0 <config_file> <app_env_file> <worker_env_file> [web_build_env_file]"
  exit 1
fi

CONFIG_FILE="$1"
APP_ENV_FILE="$2"
WORKER_ENV_FILE="$3"
WEB_BUILD_ENV_FILE="${4:-}"

load_config "${CONFIG_FILE}"
require_vars PROJECT_ID APP_ENV_SECRET WORKER_ENV_SECRET
set_project

if [[ ! -f "${APP_ENV_FILE}" ]]; then
  echo "App env file not found: ${APP_ENV_FILE}"
  exit 1
fi

if [[ ! -f "${WORKER_ENV_FILE}" ]]; then
  echo "Worker env file not found: ${WORKER_ENV_FILE}"
  exit 1
fi

ensure_secret_exists "${APP_ENV_SECRET}" "APP_NAME=griidai-api"
ensure_secret_exists "${WORKER_ENV_SECRET}" "CELERY_APP=app.core.celery.celery_app"

echo "Uploading ${APP_ENV_FILE} to Secret Manager secret ${APP_ENV_SECRET}"
gcloud secrets versions add "${APP_ENV_SECRET}" --data-file "${APP_ENV_FILE}" >/dev/null

echo "Uploading ${WORKER_ENV_FILE} to Secret Manager secret ${WORKER_ENV_SECRET}"
gcloud secrets versions add "${WORKER_ENV_SECRET}" --data-file "${WORKER_ENV_FILE}" >/dev/null

if [[ -n "${WEB_BUILD_ENV_FILE}" ]]; then
  require_vars WEB_BUILD_ENV_SECRET
  if [[ ! -f "${WEB_BUILD_ENV_FILE}" ]]; then
    echo "Web build env file not found: ${WEB_BUILD_ENV_FILE}"
    exit 1
  fi

  ensure_secret_exists "${WEB_BUILD_ENV_SECRET}" "VITE_MAPBOX_API_KEY=change-me"
  echo "Uploading ${WEB_BUILD_ENV_FILE} to Secret Manager secret ${WEB_BUILD_ENV_SECRET}"
  gcloud secrets versions add "${WEB_BUILD_ENV_SECRET}" --data-file "${WEB_BUILD_ENV_FILE}" >/dev/null
fi

echo "Secret env files synced."
