#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?PROJECT_ID is required}"
REGION="${REGION:?REGION is required}"
ORIGIN_SERVICE_NAME="${ORIGIN_SERVICE_NAME:-rtiles-origin}"
GATEWAY_SERVICE_ACCOUNT_EMAIL="${GATEWAY_SERVICE_ACCOUNT_EMAIL:?GATEWAY_SERVICE_ACCOUNT_EMAIL is required}"

gcloud run services add-iam-policy-binding "${ORIGIN_SERVICE_NAME}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --member "serviceAccount:${GATEWAY_SERVICE_ACCOUNT_EMAIL}" \
  --role "roles/run.invoker"

echo "Granted roles/run.invoker to gateway service account on ${ORIGIN_SERVICE_NAME}."
