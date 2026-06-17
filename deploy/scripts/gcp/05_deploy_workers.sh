#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"

case "${WORKER_RUNTIME:-worker-pools}" in
  vm)
    exec bash "${SCRIPT_DIR}/05_deploy_workers_vm.sh" "${CONFIG_FILE}"
    ;;
  worker-pools)
    exec bash "${SCRIPT_DIR}/05_deploy_workers_worker_pools.sh" "${CONFIG_FILE}"
    ;;
  *)
    echo "Unsupported WORKER_RUNTIME: ${WORKER_RUNTIME:-}"
    echo "Expected one of: vm, worker-pools"
    exit 1
    ;;
esac
