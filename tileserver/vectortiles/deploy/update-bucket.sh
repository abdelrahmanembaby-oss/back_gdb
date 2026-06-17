#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT_DIR}/deploy/env.sh"
NEW_BUCKET=""
REMOVE_OLD_BINDING="false"
FORCE="false"

usage() {
  cat <<USAGE
Update PMTiles bucket secret and roll origin service to use the new bucket.

Usage:
  $0 --bucket <bucket-name> [--env-file <path>] [--remove-old-binding] [--force]

Options:
  --bucket <bucket-name>    New GCS bucket name (without gs://)
  --env-file <path>         Path to env file (default: deploy/env.sh)
  --remove-old-binding      Remove origin SA objectViewer IAM binding from previous bucket
  --force                   Skip interactive confirmation
  -h, --help                Show help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bucket)
      NEW_BUCKET="$2"
      shift 2
      ;;
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --remove-old-binding)
      REMOVE_OLD_BINDING="true"
      shift
      ;;
    --force)
      FORCE="true"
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

if [[ -z "$NEW_BUCKET" ]]; then
  echo "--bucket is required"
  usage
  exit 1
fi

if [[ "$NEW_BUCKET" == gs://* ]]; then
  NEW_BUCKET="${NEW_BUCKET#gs://}"
fi
NEW_BUCKET="${NEW_BUCKET%%/}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE"
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

required_vars=(PROJECT_ID REGION ORIGIN_SERVICE PMTILES_BUCKET_SECRET)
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

gcloud config set project "$PROJECT_ID" >/dev/null

ORIGIN_SA="${ORIGIN_SERVICE}-sa@${PROJECT_ID}.iam.gserviceaccount.com"

ensure_secret() {
  local secret_name="$1"
  if ! gcloud secrets describe "$secret_name" >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" --replication-policy="automatic" >/dev/null
  fi
}

resolve_current_bucket() {
  set +e
  local v
  v="$(gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET" 2>/dev/null | tr -d '\r\n')"
  local status=$?
  set -e
  if [[ $status -ne 0 ]]; then
    printf '%s' ""
    return 0
  fi
  printf '%s' "$v"
}

CURRENT_BUCKET="$(resolve_current_bucket)"

ORIGIN_PUBLIC_URL="${PUBLIC_TILE_BASE_URL:-AUTO}"
if [[ "$ORIGIN_PUBLIC_URL" == "AUTO" ]]; then
  if [[ -n "${GATEWAY_SERVICE:-}" ]]; then
    set +e
    GW_URL="$(gcloud run services describe "$GATEWAY_SERVICE" --region "$REGION" --format='value(status.url)' 2>/dev/null)"
    local_status=$?
    set -e
    if [[ $local_status -eq 0 && -n "$GW_URL" ]]; then
      ORIGIN_PUBLIC_URL="$GW_URL"
    else
      ORIGIN_PUBLIC_URL="https://placeholder.invalid"
    fi
  else
    ORIGIN_PUBLIC_URL="https://placeholder.invalid"
  fi
fi

if [[ "$FORCE" != "true" ]]; then
  echo "Project:            $PROJECT_ID"
  echo "Region:             $REGION"
  echo "Origin service:     $ORIGIN_SERVICE"
  echo "Bucket secret:      $PMTILES_BUCKET_SECRET"
  echo "Current bucket:     ${CURRENT_BUCKET:-<none>}"
  echo "New bucket:         $NEW_BUCKET"
  echo "Public URL setting: $ORIGIN_PUBLIC_URL"
  echo ""
  printf "Type UPDATE to continue: "
  read -r confirm
  if [[ "$confirm" != "UPDATE" ]]; then
    echo "Cancelled"
    exit 1
  fi
fi

echo "==> Writing new bucket value to Secret Manager"
ensure_secret "$PMTILES_BUCKET_SECRET"
printf "%s" "$NEW_BUCKET" | gcloud secrets versions add "$PMTILES_BUCKET_SECRET" --data-file=- >/dev/null

echo "==> Ensuring origin service account can read bucket-name secret"
gcloud secrets add-iam-policy-binding "$PMTILES_BUCKET_SECRET" \
  --member="serviceAccount:${ORIGIN_SA}" \
  --role="roles/secretmanager.secretAccessor" >/dev/null

echo "==> Granting origin objectViewer on new bucket"
gcloud storage buckets add-iam-policy-binding "gs://${NEW_BUCKET}" \
  --member="serviceAccount:${ORIGIN_SA}" \
  --role="roles/storage.objectViewer" >/dev/null

echo "==> Rolling origin service with new bucket"
gcloud run deploy "$ORIGIN_SERVICE" \
  --image="protomaps/go-pmtiles:v1.22.1" \
  --region="$REGION" \
  --service-account="$ORIGIN_SA" \
  --no-allow-unauthenticated \
  --port=8080 \
  --memory=8Gi \
  --cpu=4 \
  --max-instances="${ORIGIN_MAX_INSTANCES:-5}" \
  --min-instances=0 \
  --execution-environment=gen2 \
  --set-secrets="PMTILES_BUCKET=${PMTILES_BUCKET_SECRET}:latest" \
  --args="serve,.,--bucket=gs://${NEW_BUCKET},--cache-size=${ORIGIN_CACHE_SIZE_MB:-500},--public-url=${ORIGIN_PUBLIC_URL}"

if [[ "$REMOVE_OLD_BINDING" == "true" && -n "$CURRENT_BUCKET" && "$CURRENT_BUCKET" != "$NEW_BUCKET" ]]; then
  echo "==> Removing objectViewer IAM binding from previous bucket"
  gcloud storage buckets remove-iam-policy-binding "gs://${CURRENT_BUCKET}" \
    --member="serviceAccount:${ORIGIN_SA}" \
    --role="roles/storage.objectViewer" >/dev/null || true
fi

echo ""
echo "Bucket update complete"
echo "New bucket: gs://${NEW_BUCKET}"
echo "Origin service rolled with new bucket value"
