#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"

require_vars \
  PROJECT_ID APP_ENV_SECRET WORKER_ENV_SECRET SQL_DB_PASSWORD_SECRET \
  FLOWER_BASIC_AUTH_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET VECTOR_API_KEYS_SECRET VECTOR_BUCKET_SECRET \
  RASTER_API_KEYS_SECRET RASTER_BUCKET_SECRET APP_ENV_FILE WORKER_ENV_FILE

set_project

APP_ENV_FILE_PATH="$(resolve_config_path "${APP_ENV_FILE}")"
WORKER_ENV_FILE_PATH="$(resolve_config_path "${WORKER_ENV_FILE}")"
WEB_ENV_FILE_PATH="$(resolve_config_path "${WEB_ENV_FILE:-}")"
SECRET_VALUES_FILE_PATH="$(resolve_config_path "${SECRET_VALUES_FILE:-}")"

if [[ ! -f "${APP_ENV_FILE_PATH}" ]]; then
  echo "App env file not found: ${APP_ENV_FILE_PATH}"
  exit 1
fi

if [[ ! -f "${WORKER_ENV_FILE_PATH}" ]]; then
  echo "Worker env file not found: ${WORKER_ENV_FILE_PATH}"
  exit 1
fi

set_common_labels "secret-app-env"
ensure_secret_exists "${APP_ENV_SECRET}" "APP_ENV=production" "${COMMON_LABELS}"
set_common_labels "secret-worker-env"
ensure_secret_exists "${WORKER_ENV_SECRET}" "CELERY_RESULT_EXPIRES=86400" "${COMMON_LABELS}"
echo "Uploading ${APP_ENV_FILE_PATH} to Secret Manager secret ${APP_ENV_SECRET}"
gcloud secrets versions add "${APP_ENV_SECRET}" --data-file "${APP_ENV_FILE_PATH}" >/dev/null

echo "Uploading ${WORKER_ENV_FILE_PATH} to Secret Manager secret ${WORKER_ENV_SECRET}"
gcloud secrets versions add "${WORKER_ENV_SECRET}" --data-file "${WORKER_ENV_FILE_PATH}" >/dev/null

if [[ -n "${WEB_ENV_FILE_PATH}" && -f "${WEB_ENV_FILE_PATH}" ]]; then
  require_vars WEB_BUILD_ENV_SECRET
  set_common_labels "secret-web-env"
  ensure_secret_exists "${WEB_BUILD_ENV_SECRET}" "VITE_MAPBOX_API_KEY=change-me" "${COMMON_LABELS}"
  echo "Uploading ${WEB_ENV_FILE_PATH} to Secret Manager secret ${WEB_BUILD_ENV_SECRET}"
  gcloud secrets versions add "${WEB_BUILD_ENV_SECRET}" --data-file "${WEB_ENV_FILE_PATH}" >/dev/null
fi

set_common_labels "secret-vector-bucket"
upsert_secret_value "${VECTOR_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}" "${COMMON_LABELS}"
set_common_labels "secret-raster-bucket"
upsert_secret_value "${RASTER_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}" "${COMMON_LABELS}"

  if [[ -n "${SECRET_VALUES_FILE_PATH}" && -f "${SECRET_VALUES_FILE_PATH}" ]]; then
  # shellcheck disable=SC1090
  source "${SECRET_VALUES_FILE_PATH}"

  require_vars \
    SQL_DB_PASSWORD_VALUE FLOWER_BASIC_AUTH_VALUE INTERNAL_TASK_UPDATE_TOKEN_VALUE \
    VECTOR_API_KEYS_CSV_VALUE RASTER_API_KEYS_CSV_VALUE

  set_common_labels "secret-sql-password"
  upsert_secret_value "${SQL_DB_PASSWORD_SECRET}" "${SQL_DB_PASSWORD_VALUE}" "${COMMON_LABELS}"
  set_common_labels "secret-flower-auth"
  upsert_secret_value "${FLOWER_BASIC_AUTH_SECRET}" "${FLOWER_BASIC_AUTH_VALUE}" "${COMMON_LABELS}"
  set_common_labels "secret-internal-task-update-token"
  upsert_secret_value "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}" "${INTERNAL_TASK_UPDATE_TOKEN_VALUE}" "${COMMON_LABELS}"
  set_common_labels "secret-vector-api-keys"
  upsert_secret_value "${VECTOR_API_KEYS_SECRET}" "${VECTOR_API_KEYS_CSV_VALUE}" "${COMMON_LABELS}"
  set_common_labels "secret-raster-api-keys"
  upsert_secret_value "${RASTER_API_KEYS_SECRET}" "${RASTER_API_KEYS_CSV_VALUE}" "${COMMON_LABELS}"

  if is_true "${OBSERVABILITY_ENABLED:-false}"; then
    require_vars PROMETHEUS_METRICS_TOKEN_SECRET GRAFANA_ADMIN_PASSWORD_SECRET
    require_vars PROMETHEUS_METRICS_TOKEN_VALUE GRAFANA_ADMIN_PASSWORD_VALUE

    set_common_labels "secret-prometheus-metrics-token"
    upsert_secret_value "${PROMETHEUS_METRICS_TOKEN_SECRET}" "${PROMETHEUS_METRICS_TOKEN_VALUE}" "${COMMON_LABELS}"
    set_common_labels "secret-grafana-admin-password"
    upsert_secret_value "${GRAFANA_ADMIN_PASSWORD_SECRET}" "${GRAFANA_ADMIN_PASSWORD_VALUE}" "${COMMON_LABELS}"
  fi
fi

echo "Secret env files synced."
