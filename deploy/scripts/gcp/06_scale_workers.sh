#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <light_count> [heavy_count] <config_file>"
  exit 1
fi

LIGHT_COUNT="$1"
if [[ $# -eq 2 ]]; then
  HEAVY_COUNT="0"
  CONFIG_FILE="$2"
else
  HEAVY_COUNT="$2"
  CONFIG_FILE="$3"
fi

if ! [[ "${LIGHT_COUNT}" =~ ^[0-9]+$ ]] || ! [[ "${HEAVY_COUNT}" =~ ^[0-9]+$ ]]; then
  echo "light_count and heavy_count must be integers"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

load_config "${CONFIG_FILE}"
set_project

case "${WORKER_RUNTIME:-worker-pools}" in
  vm)
    require_vars WORKER_VM_NAME ZONE
    echo "Scaling celery-light=${LIGHT_COUNT} on VM ${WORKER_VM_NAME}..."
    gcloud compute ssh "${WORKER_VM_NAME}" --zone "${ZONE}" --command \
      "sudo docker compose --env-file /opt/griidai/.env -f /opt/griidai/docker-compose.workers.yml up -d --scale celery-light=${LIGHT_COUNT}" \
      --tunnel-through-iap
    ;;
  worker-pools)
    require_vars REGION CELERY_LIGHT_WORKER_POOL_NAME
    echo "Scaling worker pools: light=${LIGHT_COUNT}..."
    gcloud beta run worker-pools update "${CELERY_LIGHT_WORKER_POOL_NAME}" \
      --region "${REGION}" \
      --instances "${LIGHT_COUNT}"
    if is_true "${ENABLE_CELERY_HEAVY_POOL:-false}"; then
      gcloud beta run worker-pools update "${CELERY_HEAVY_WORKER_POOL_NAME}" \
        --region "${REGION}" \
        --instances "${HEAVY_COUNT}"
    fi
    ;;
  *)
    echo "Unsupported WORKER_RUNTIME: ${WORKER_RUNTIME:-}"
    exit 1
    ;;
esac

echo "Scale operation complete."
