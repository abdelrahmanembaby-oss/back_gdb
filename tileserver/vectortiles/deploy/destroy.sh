#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT_DIR}/deploy/env.sh"

FORCE="false"
DELETE_BUCKET_OBJECTS="false"
DELETE_BUCKET="false"
DELETE_ARTIFACT_REPO="false"
DELETE_SECRETS="true"
DELETE_SERVICE_ACCOUNTS="true"
DISABLE_APIS="false"

usage() {
  cat <<USAGE
Destroy resources created by deploy.sh.

Usage:
  $0 [--env-file <path>] [--force] [options]

Options:
  --env-file <path>         Path to env file (default: deploy/env.sh)
  --force                   Skip interactive confirmation
  --delete-bucket-objects   Delete all objects from bucket resolved via PMTILES_BUCKET_SECRET
  --delete-bucket           Delete bucket resolved via PMTILES_BUCKET_SECRET (implies --delete-bucket-objects)
  --delete-artifact-repo    Delete Artifact Registry repository AR_REPO
  --keep-secrets            Keep Secret Manager secrets
  --keep-service-accounts   Keep service accounts
  --disable-apis            Disable APIs enabled by deploy.sh
  -h, --help                Show this help

Examples:
  $0 --env-file deploy/env.sh --force
  $0 --force --delete-bucket-objects
  $0 --force --delete-bucket --delete-artifact-repo --disable-apis
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --force)
      FORCE="true"
      shift
      ;;
    --delete-bucket-objects)
      DELETE_BUCKET_OBJECTS="true"
      shift
      ;;
    --delete-bucket)
      DELETE_BUCKET="true"
      DELETE_BUCKET_OBJECTS="true"
      shift
      ;;
    --delete-artifact-repo)
      DELETE_ARTIFACT_REPO="true"
      shift
      ;;
    --keep-secrets)
      DELETE_SECRETS="false"
      shift
      ;;
    --keep-service-accounts)
      DELETE_SERVICE_ACCOUNTS="false"
      shift
      ;;
    --disable-apis)
      DISABLE_APIS="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1"
      usage
      exit 1
      ;;
  esac
done

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE"
  echo "Copy $ROOT_DIR/deploy/env.example to deploy/env.sh and update values."
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

required_vars=(
  PROJECT_ID REGION PMTILES_BUCKET_SECRET ORIGIN_SERVICE GATEWAY_SERVICE AR_REPO
)
for var in "${required_vars[@]}"; do
  if [[ -z "${!var:-}" ]]; then
    echo "Missing required variable: $var"
    exit 1
  fi
done

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud is required"
  exit 1
fi

resolve_bucket_name() {
  local bucket_value
  set +e
  bucket_value="$(gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET" 2>/dev/null | tr -d '\r\n')"
  local status=$?
  set -e
  if [[ $status -ne 0 || -z "$bucket_value" ]]; then
    bucket_value="${PMTILES_BUCKET:-}"
  fi
  printf '%s' "$bucket_value"
}

ORIGIN_SA="${ORIGIN_SERVICE}-sa@${PROJECT_ID}.iam.gserviceaccount.com"
GATEWAY_SA="${GATEWAY_SERVICE}-sa@${PROJECT_ID}.iam.gserviceaccount.com"
CURRENT_PMTILES_BUCKET="$(resolve_bucket_name)"

summary() {
  echo "Project:              $PROJECT_ID"
  echo "Region:               $REGION"
  echo "Origin service:       $ORIGIN_SERVICE"
  echo "Gateway service:      $GATEWAY_SERVICE"
  if [[ -n "$CURRENT_PMTILES_BUCKET" ]]; then
    echo "PMTiles bucket:       gs://$CURRENT_PMTILES_BUCKET"
  else
    echo "PMTiles bucket:       <unresolved>"
  fi
  echo "Delete bucket objects:$DELETE_BUCKET_OBJECTS"
  echo "Delete bucket:        $DELETE_BUCKET"
  echo "Delete artifact repo: $DELETE_ARTIFACT_REPO"
  echo "Delete secrets:       $DELETE_SECRETS"
  echo "Delete service accts: $DELETE_SERVICE_ACCOUNTS"
  echo "Disable APIs:         $DISABLE_APIS"
}

if [[ "$FORCE" != "true" ]]; then
  echo "About to destroy GCP resources with this configuration:"
  summary
  echo ""
  printf "Type DELETE to continue: "
  read -r confirm
  if [[ "$confirm" != "DELETE" ]]; then
    echo "Cancelled"
    exit 1
  fi
fi

gcloud config set project "$PROJECT_ID" >/dev/null

safe_run() {
  set +e
  "$@"
  local status=$?
  set -e
  if [[ $status -ne 0 ]]; then
    echo "Warning: command failed (continuing): $*"
  fi
}

echo "==> Deleting Cloud Run services"
safe_run gcloud run services delete "$GATEWAY_SERVICE" --region "$REGION" --quiet
safe_run gcloud run services delete "$ORIGIN_SERVICE" --region "$REGION" --quiet

echo "==> Removing bucket IAM binding for origin service account"
if [[ -n "$CURRENT_PMTILES_BUCKET" ]]; then
  safe_run gcloud storage buckets remove-iam-policy-binding "gs://${CURRENT_PMTILES_BUCKET}" \
    --member="serviceAccount:${ORIGIN_SA}" \
    --role="roles/storage.objectViewer"
else
  echo "Warning: skipped bucket IAM cleanup because bucket value could not be resolved."
fi

if [[ "$DELETE_BUCKET_OBJECTS" == "true" ]]; then
  if [[ -z "$CURRENT_PMTILES_BUCKET" ]]; then
    echo "Warning: skipped bucket object deletion because bucket value could not be resolved."
  else
    echo "==> Deleting objects from bucket"
    safe_run gcloud storage rm --recursive "gs://${CURRENT_PMTILES_BUCKET}/**"
  fi
fi

if [[ "$DELETE_BUCKET" == "true" ]]; then
  if [[ -z "$CURRENT_PMTILES_BUCKET" ]]; then
    echo "Warning: skipped bucket deletion because bucket value could not be resolved."
  else
    echo "==> Deleting bucket"
    safe_run gcloud storage buckets delete "gs://${CURRENT_PMTILES_BUCKET}" --quiet
  fi
fi

if [[ "$DELETE_ARTIFACT_REPO" == "true" ]]; then
  echo "==> Deleting Artifact Registry repository"
  safe_run gcloud artifacts repositories delete "$AR_REPO" --location "$REGION" --quiet
fi

if [[ "$DELETE_SECRETS" == "true" ]]; then
  echo "==> Deleting Secret Manager secrets"
  if [[ -n "${API_KEYS_SECRET:-}" ]]; then
    safe_run gcloud secrets delete "$API_KEYS_SECRET" --quiet
  fi
  safe_run gcloud secrets delete "$PMTILES_BUCKET_SECRET" --quiet
fi

if [[ "$DELETE_SERVICE_ACCOUNTS" == "true" ]]; then
  echo "==> Deleting service accounts"
  safe_run gcloud iam service-accounts delete "$GATEWAY_SA" --quiet
  safe_run gcloud iam service-accounts delete "$ORIGIN_SA" --quiet
fi

if [[ "$DISABLE_APIS" == "true" ]]; then
  echo "==> Disabling APIs"
  safe_run gcloud services disable run.googleapis.com --force
  safe_run gcloud services disable cloudbuild.googleapis.com --force
  safe_run gcloud services disable artifactregistry.googleapis.com --force
  safe_run gcloud services disable secretmanager.googleapis.com --force
fi

echo ""
echo "Destroy complete."
echo "Review manually if you used shared resources (bucket/repo/secrets/APIs)."
