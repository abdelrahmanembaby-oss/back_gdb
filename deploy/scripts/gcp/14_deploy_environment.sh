#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"
DEPLOY_TARGET="${2:-all}"

load_config "${CONFIG_FILE}"

run_step() {
  local script_name="$1"
  echo
  echo "==> Running ${script_name}"
  bash "${SCRIPT_DIR}/${script_name}" "${CONFIG_FILE}"
}

case "${DEPLOY_TARGET}" in
  infra)
    run_step "01_bootstrap_gcp.sh"
    run_step "02_sync_secret_env_files.sh"
    ;;
  all)
    run_step "01_bootstrap_gcp.sh"
    run_step "02_sync_secret_env_files.sh"
    bash "${SCRIPT_DIR}/03_build_and_push_images.sh" "${CONFIG_FILE}" all
    run_step "04_deploy_cloud_run_api.sh"
    run_step "08_deploy_frontend_cloud_run.sh"
    run_step "15_deploy_global_edge.sh"
    run_step "05_deploy_workers.sh"
    run_step "11_deploy_flower_cloud_run.sh"
    if is_true "${OBSERVABILITY_ENABLED:-false}"; then
      run_step "16_deploy_observability_vm.sh"
    else
      echo
      echo "==> Skipping 16_deploy_observability_vm.sh because OBSERVABILITY_ENABLED=false"
    fi
    run_step "12_deploy_vector_tiles_cloud_run.sh"
    run_step "13_deploy_raster_tiles_cloud_run.sh"
    run_step "09_inventory_environment_resources.sh"
    ;;
  edge)
    run_step "15_deploy_global_edge.sh"
    ;;
  observability)
    if is_true "${OBSERVABILITY_ENABLED:-false}"; then
      run_step "16_deploy_observability_vm.sh"
    else
      echo "Observability is disabled in ${CONFIG_FILE}"
      exit 1
    fi
    ;;
  identity)
    run_step "07_bootstrap_github_actions_identity.sh"
    ;;
  *)
    echo "Invalid deploy target: ${DEPLOY_TARGET}"
    echo "Expected one of: infra, all, edge, observability, identity"
    exit 1
    ;;
esac
