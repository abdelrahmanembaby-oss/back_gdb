#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION NETWORK SUBNET ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME \
  WEB_SERVICE_NAME WEB_RUN_MIN_INSTANCES WEB_RUN_MAX_INSTANCES \
  WEB_RUN_CPU WEB_RUN_MEMORY WEB_RUN_CONCURRENCY

set_project
set_image_refs
set_runtime_service_account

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
  --network "${NETWORK}"
  --subnet "${SUBNET}"
  --vpc-egress "${WEB_VPC_EGRESS:-private-ranges-only}"
  --ingress "${WEB_INGRESS:-all}"
)

if [[ "${WEB_ALLOW_UNAUTHENTICATED:-true}" == "true" ]]; then
  DEPLOY_CMD+=(--allow-unauthenticated)
else
  DEPLOY_CMD+=(--no-allow-unauthenticated)
fi

echo "Deploying Frontend Cloud Run service: ${WEB_SERVICE_NAME}"
"${DEPLOY_CMD[@]}"

WEB_SERVICE_URL="$(gcloud run services describe "${WEB_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

echo "Frontend Cloud Run deployment complete."
echo "Service URL: ${WEB_SERVICE_URL}"
