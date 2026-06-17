#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GCP_SCRIPT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck disable=SC1091
source "${GCP_SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${GCP_SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
set_project

ADMIN_JOB_NAME="${ADMIN_JOB_NAME:-${RESOURCE_PREFIX}-admin-job}"

echo "Executing Cloud Run admin job: ${ADMIN_JOB_NAME}"
gcloud run jobs execute "${ADMIN_JOB_NAME}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --wait

echo "Admin job execution complete."
echo "Execution history: gcloud run jobs executions list --job ${ADMIN_JOB_NAME} --project ${PROJECT_ID} --region ${REGION}"
