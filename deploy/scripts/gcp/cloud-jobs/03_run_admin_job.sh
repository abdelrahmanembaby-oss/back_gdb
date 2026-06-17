#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${1:-${SCRIPT_DIR}/../config.env.example}"

bash "${SCRIPT_DIR}/01_deploy_admin_job.sh" "${CONFIG_FILE}"
bash "${SCRIPT_DIR}/02_execute_admin_job.sh" "${CONFIG_FILE}"
