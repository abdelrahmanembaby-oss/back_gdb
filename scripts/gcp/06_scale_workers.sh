#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <light_count> <heavy_count> [config_file]"
  exit 1
fi

LIGHT_COUNT="$1"
HEAVY_COUNT="$2"

if ! [[ "${LIGHT_COUNT}" =~ ^[0-9]+$ ]] || ! [[ "${HEAVY_COUNT}" =~ ^[0-9]+$ ]]; then
  echo "light_count and heavy_count must be integers"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${3:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars PROJECT_ID
set_project

case "${WORKER_RUNTIME:-vm}" in
  vm)
    require_vars WORKER_VM_NAME ZONE
    echo "Scaling celery-light=${LIGHT_COUNT}, celery-heavy=${HEAVY_COUNT} on VM ${WORKER_VM_NAME}..."
    gcloud compute ssh "${WORKER_VM_NAME}" --zone "${ZONE}" --command \
      "sudo docker compose --env-file /opt/griidai/.env -f /opt/griidai/docker-compose.workers.yml up -d --scale celery-light=${LIGHT_COUNT} --scale celery-heavy=${HEAVY_COUNT}" \
      --tunnel-through-iap
    ;;
  worker-pools)
    require_vars REGION CELERY_LIGHT_WORKER_POOL_NAME CELERY_HEAVY_WORKER_POOL_NAME
    echo "Scaling worker pools: light=${LIGHT_COUNT}, heavy=${HEAVY_COUNT}..."
    gcloud beta run worker-pools update "${CELERY_LIGHT_WORKER_POOL_NAME}" \
      --region "${REGION}" \
      --instances "${LIGHT_COUNT}"
    gcloud beta run worker-pools update "${CELERY_HEAVY_WORKER_POOL_NAME}" \
      --region "${REGION}" \
      --instances "${HEAVY_COUNT}"
    ;;
  *)
    echo "Unsupported WORKER_RUNTIME: ${WORKER_RUNTIME:-}"
    exit 1
    ;;
esac

echo "Scale operation complete."
