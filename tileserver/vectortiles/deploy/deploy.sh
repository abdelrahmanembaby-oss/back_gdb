#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${1:-$ROOT_DIR/deploy/env.sh}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE"
  echo "Copy $ROOT_DIR/deploy/env.example to deploy/env.sh and update values."
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

required_vars=(
  PROJECT_ID REGION PMTILES_BUCKET_SECRET ORIGIN_SERVICE GATEWAY_SERVICE
  AR_REPO ALLOWED_ORIGINS API_KEYS_SECRET NETWORK SUBNET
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

gcloud config set project "$PROJECT_ID" >/dev/null

resolve_bucket_name() {
  local bucket_value
  set +e
  bucket_value="$(gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET" 2>/dev/null | tr -d '\r\n')"
  local status=$?
  set -e

  if [[ $status -ne 0 || -z "$bucket_value" ]]; then
    if [[ -n "${PMTILES_BUCKET:-}" ]]; then
      echo "Warning: could not resolve PMTILES_BUCKET_SECRET, falling back to PMTILES_BUCKET from env file."
      bucket_value="${PMTILES_BUCKET}"
    else
      echo "Unable to resolve bucket name from secret: $PMTILES_BUCKET_SECRET"
      echo "Run ./deploy/create-secrets.sh first or set PMTILES_BUCKET in env.sh as fallback."
      exit 1
    fi
  fi
  printf '%s' "$bucket_value"
}

echo "==> Enabling required Google Cloud APIs"
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com

ORIGIN_SA="${ORIGIN_SERVICE}-sa@${PROJECT_ID}.iam.gserviceaccount.com"
GATEWAY_SA="${GATEWAY_SERVICE}-sa@${PROJECT_ID}.iam.gserviceaccount.com"

create_sa_if_missing() {
  local account_id="$1"
  local display_name="$2"
  if ! gcloud iam service-accounts describe "${account_id}@${PROJECT_ID}.iam.gserviceaccount.com" >/dev/null 2>&1; then
    gcloud iam service-accounts create "$account_id" --display-name "$display_name"
  fi
}

echo "==> Creating service accounts"
create_sa_if_missing "${ORIGIN_SERVICE}-sa" "PMTiles Origin Service"
create_sa_if_missing "${GATEWAY_SERVICE}-sa" "PMTiles Gateway Service"

echo "==> Creating Artifact Registry repository if needed"
if ! gcloud artifacts repositories describe "$AR_REPO" --location "$REGION" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$AR_REPO" \
    --repository-format=docker \
    --location="$REGION" \
    --description="PMTiles gateway images"
fi

if [[ -z "${GATEWAY_IMAGE:-}" ]]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  GATEWAY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/pmtiles-gateway:${TS}"
fi

CURRENT_PMTILES_BUCKET="$(resolve_bucket_name)"
echo "==> Using PMTiles bucket from secret ${PMTILES_BUCKET_SECRET}: ${CURRENT_PMTILES_BUCKET}"

echo "==> Granting storage access to origin service account"
gcloud storage buckets add-iam-policy-binding "gs://${CURRENT_PMTILES_BUCKET}" \
  --member="serviceAccount:${ORIGIN_SA}" \
  --role="roles/storage.objectViewer" >/dev/null

echo "==> Granting origin access to bucket-name secret"
gcloud secrets add-iam-policy-binding "$PMTILES_BUCKET_SECRET" \
  --member="serviceAccount:${ORIGIN_SA}" \
  --role="roles/secretmanager.secretAccessor" >/dev/null

echo "==> Building gateway container image"
TILESERVER_ROOT="$(cd "$ROOT_DIR/.." && pwd)"
BUILD_CONFIG="$(mktemp)"
cat > "$BUILD_CONFIG" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args:
      - build
      - -f
      - vectortiles/services/gateway/Dockerfile
      - -t
      - ${GATEWAY_IMAGE}
      - .
images:
  - ${GATEWAY_IMAGE}
EOF
gcloud builds submit "$TILESERVER_ROOT" --config "$BUILD_CONFIG"
rm -f "$BUILD_CONFIG"

deploy_origin_service() {
  local public_url="$1"
  local bucket_name="$2"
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
    --network="$NETWORK" \
    --subnet="$SUBNET" \
    --vpc-egress="${ORIGIN_VPC_EGRESS:-private-ranges-only}" \
    --ingress="${ORIGIN_INGRESS:-internal}" \
    --set-secrets="PMTILES_BUCKET=${PMTILES_BUCKET_SECRET}:latest" \
    --args="serve,.,--bucket=gs://${bucket_name},--cache-size=${ORIGIN_CACHE_SIZE_MB:-500},--public-url=${public_url}"
}

ORIGIN_PUBLIC_URL="${PUBLIC_TILE_BASE_URL:-AUTO}"
if [[ "$ORIGIN_PUBLIC_URL" == "AUTO" ]]; then
  ORIGIN_PUBLIC_URL="https://placeholder.invalid"
fi

echo "==> Deploying private PMTiles origin service"
deploy_origin_service "$ORIGIN_PUBLIC_URL" "$CURRENT_PMTILES_BUCKET"

ORIGIN_URL="$(gcloud run services describe "$ORIGIN_SERVICE" --region "$REGION" --format='value(status.url)')"

echo "==> Allowing gateway service account to invoke origin"
gcloud run services add-iam-policy-binding "$ORIGIN_SERVICE" \
  --region="$REGION" \
  --member="serviceAccount:${GATEWAY_SA}" \
  --role="roles/run.invoker" >/dev/null

echo "==> Granting gateway access to secrets"
gcloud secrets add-iam-policy-binding "$API_KEYS_SECRET" \
  --member="serviceAccount:${GATEWAY_SA}" \
  --role="roles/secretmanager.secretAccessor" >/dev/null

SECRETS_SPEC="API_KEYS_CSV=${API_KEYS_SECRET}:latest"

ENV_YAML="$(mktemp)"
cat > "$ENV_YAML" <<ENVVARS
ORIGIN_BASE_URL: "${ORIGIN_URL}"
ORIGIN_REQUIRE_ID_TOKEN: "true"
ORIGIN_AUDIENCE: "${ORIGIN_URL}"
ALLOWED_ORIGINS: "${ALLOWED_ORIGINS}"
ALLOWED_REFERER_HOSTS: "${ALLOWED_REFERER_HOSTS:-}"
ENABLE_REQUEST_LOG: "true"
ALLOW_API_KEY_QUERY: "true"
API_KEY_HEADER: "x-api-key"
UPSTREAM_TIMEOUT_SECONDS: "30"
USE_REDIS_KEYS: "${USE_REDIS_KEYS:-false}"
REDIS_URL: "${REDIS_URL:-}"
REDIS_HOST: "${REDIS_HOST:-}"
REDIS_PORT: "${REDIS_PORT:-6379}"
REDIS_AUTH_STRING: "${REDIS_AUTH_STRING:-}"
REDIS_DB: "${REDIS_DB:-0}"
REDIS_KEY_PREFIX: "${REDIS_KEY_PREFIX:-active-session:}"
REDIS_LOOKUP_TIMEOUT_SECONDS: "${REDIS_LOOKUP_TIMEOUT_SECONDS:-2}"
ENVVARS

echo "==> Deploying public gateway service"
gcloud run deploy "$GATEWAY_SERVICE" \
  --image="$GATEWAY_IMAGE" \
  --region="$REGION" \
  --service-account="$GATEWAY_SA" \
  --allow-unauthenticated \
  --port=8080 \
  --memory=512Mi \
  --cpu=1 \
  --max-instances="${GATEWAY_MAX_INSTANCES:-20}" \
  --min-instances="${GATEWAY_MIN_INSTANCES:-0}" \
  --execution-environment=gen2 \
  --network="$NETWORK" \
  --subnet="$SUBNET" \
  --vpc-egress="${GATEWAY_VPC_EGRESS:-all-traffic}" \
  --ingress="${GATEWAY_INGRESS:-all}" \
  --env-vars-file="$ENV_YAML" \
  --set-secrets="${SECRETS_SPEC}"

rm -f "$ENV_YAML"

GATEWAY_URL="$(gcloud run services describe "$GATEWAY_SERVICE" --region "$REGION" --format='value(status.url)')"

if [[ "${PUBLIC_TILE_BASE_URL:-AUTO}" == "AUTO" ]]; then
  echo "==> Updating origin public URL to gateway run.app URL"
  deploy_origin_service "$GATEWAY_URL" "$CURRENT_PMTILES_BUCKET"
fi

echo ""
echo "Deployment complete"
echo "Origin (private):  ${ORIGIN_URL}"
echo "Gateway (public): ${GATEWAY_URL}"
echo ""
echo "Next steps:"
echo "1) Point custom domain (e.g. tiles.example.com) to gateway service."
echo "2) Upload PMTiles to gs://${CURRENT_PMTILES_BUCKET}."
echo "3) Test with:"
echo "   curl -i -H 'Origin: https://example.com' -H 'X-API-Key: <your-api-key>' ${GATEWAY_URL}/<tileset>.json"
