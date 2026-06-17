#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${1:-$ROOT_DIR/deploy/env.sh}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE"
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

required_vars=(PROJECT_ID API_KEYS_SECRET PMTILES_BUCKET_SECRET)
for var in "${required_vars[@]}"; do
  if [[ -z "${!var:-}" ]]; then
    echo "Missing required variable: $var"
    exit 1
  fi
done

gcloud config set project "$PROJECT_ID" >/dev/null

create_secret_if_missing() {
  local secret_name="$1"
  if ! gcloud secrets describe "$secret_name" >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" --replication-policy="automatic" >/dev/null
  fi
}

to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

random_hex() {
  openssl rand -hex "$1"
}

create_secret_if_missing "$API_KEYS_SECRET"
API_KEYS_VALUE="${API_KEYS_VALUE:-${API_KEYS_CSV:-}}"
if [[ -z "$API_KEYS_VALUE" ]]; then
  API_KEYS_VALUE="$(random_hex 24)"
fi
printf "%s" "$API_KEYS_VALUE" | gcloud secrets versions add "$API_KEYS_SECRET" --data-file=- >/dev/null
echo "Created new version for secret: $API_KEYS_SECRET"
echo "API keys value (store securely): $API_KEYS_VALUE"

create_secret_if_missing "$PMTILES_BUCKET_SECRET"
PMTILES_BUCKET_VALUE="${PMTILES_BUCKET_VALUE:-${PMTILES_BUCKET:-}}"
if [[ -z "$PMTILES_BUCKET_VALUE" ]]; then
  echo "Missing PMTILES_BUCKET or PMTILES_BUCKET_VALUE for bucket secret bootstrap"
  exit 1
fi
printf "%s" "$PMTILES_BUCKET_VALUE" | gcloud secrets versions add "$PMTILES_BUCKET_SECRET" --data-file=- >/dev/null

echo "Created new version for secret: $PMTILES_BUCKET_SECRET"
echo "PMTiles bucket value: $PMTILES_BUCKET_VALUE"
