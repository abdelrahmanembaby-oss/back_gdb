#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?PROJECT_ID is required}"
BUCKET_NAME="${BUCKET_NAME:?BUCKET_NAME is required}"
ORIGIN_SERVICE_ACCOUNT_EMAIL="${ORIGIN_SERVICE_ACCOUNT_EMAIL:?ORIGIN_SERVICE_ACCOUNT_EMAIL is required}"

# Allow origin service account to read private COG objects.
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --project "${PROJECT_ID}" \
  --member "serviceAccount:${ORIGIN_SERVICE_ACCOUNT_EMAIL}" \
  --role "roles/storage.objectViewer"

# Allow origin service account to read Secret Manager values injected at deploy-time.
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member "serviceAccount:${ORIGIN_SERVICE_ACCOUNT_EMAIL}" \
  --role "roles/secretmanager.secretAccessor"

echo "Granted bucket read + secret accessor permissions to ${ORIGIN_SERVICE_ACCOUNT_EMAIL}."
