#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME \
  WEB_SERVICE_NAME WEB_RUN_MIN_INSTANCES WEB_RUN_MAX_INSTANCES \
  WEB_RUN_CPU WEB_RUN_MEMORY WEB_RUN_CONCURRENCY

set_project
set_image_refs
set_runtime_service_account
print_build_state_summary "web" "web"
log_expected_image_ref "Frontend" "${WEB_IMAGE}"
build_cloud_run_network_args "${WEB_VPC_EGRESS:-private-ranges-only}"
set_common_labels "web"

DEPLOY_CMD=(
  gcloud run deploy "${WEB_SERVICE_NAME}"
  --image "${WEB_IMAGE}"
  --region "${REGION}"
  --platform managed
  --port "80"
  --service-account "${RUNTIME_SA_EMAIL}"
  --cpu "${WEB_RUN_CPU}"
  --memory "${WEB_RUN_MEMORY}"
  --concurrency "${WEB_RUN_CONCURRENCY}"
  --min-instances "${WEB_RUN_MIN_INSTANCES}"
  --max-instances "${WEB_RUN_MAX_INSTANCES}"
  --execution-environment gen2
  --ingress "${WEB_INGRESS:-all}"
  --labels "${COMMON_LABELS}"
)
DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

if is_true "${WEB_ALLOW_UNAUTHENTICATED:-true}"; then
  DEPLOY_CMD+=(--allow-unauthenticated)
else
  DEPLOY_CMD+=(--no-allow-unauthenticated)
fi

echo "Deploying Frontend Cloud Run service: ${WEB_SERVICE_NAME}"
"${DEPLOY_CMD[@]}"

echo "Frontend Cloud Run deployment complete."
log_cloud_run_service_release "Frontend" "${WEB_SERVICE_NAME}" "${REGION}" "${WEB_IMAGE}"
