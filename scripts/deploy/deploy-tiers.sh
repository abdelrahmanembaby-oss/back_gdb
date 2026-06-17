#!/bin/bash
set -e

# Usage: ./scripts/deploy/deploy-tiers.sh [development|production] [optional_sha]
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env"

if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

if [[ -z "${GCS_HMAC_ACCESS_KEY:-}" || -z "${GCS_HMAC_SECRET_KEY:-}" ]]; then
    echo "❌ Missing GCS_HMAC_ACCESS_KEY or GCS_HMAC_SECRET_KEY. Expected in ${ENV_FILE} or exported in the shell."
    exit 1
fi

ENV=${1:-development}
PROJECT_ID="assetrx-slr"
REGION="us-east1"
SHA=${2:-$(git rev-parse --short HEAD)}
IMAGE="us-east1-docker.pkg.dev/${PROJECT_ID}/griidai-docker/griidai-runner:${SHA}"
SA="griidai-backend-sa@${PROJECT_ID}.iam.gserviceaccount.com"

# Resolve Prefix (Must match CLOUD_RUN_JOB_PREFIX in app/core/config.py)
PREFIX="griidai-job-${ENV}"

echo "🚀 Starting Parallel Deployment of 6 GIS Worker Tiers for environment: $ENV"
echo "📦 Using Image Tag: $SHA"

# Tier Specs (Cloud Run only; batch tiers are managed separately via Batch)
TIERS=(
    "cloudrun-xs:1:2Gi"
    "cloudrun-s:2:4Gi"
    "cloudrun-m:4:8Gi"
    "cloudrun-l:4:16Gi"
    "cloudrun-xl:6:24Gi"
    "cloudrun-xxl:8:32Gi"
)

for tier in "${TIERS[@]}"; do
    IFS=":" read -r TIER_NAME CPU MEMORY <<< "$tier"
    FULL_JOB_NAME="${PREFIX}-${TIER_NAME}"
    
    # Convert Gi to MiB for the app to consume (e.g. 2Gi -> 2048)
    MEM_NUM=${MEMORY%Gi}
    MEM_MIB=$((MEM_NUM * 1024))

    echo "🏗️  Deploying $FULL_JOB_NAME (CPU: $CPU, RAM: $MEMORY)..."
    
    # Run in background with & to enable parallel deployment
    gcloud run jobs deploy "$FULL_JOB_NAME" \
        --image="$IMAGE" \
        --region="$REGION" \
        --cpu="$CPU" \
        --memory="$MEMORY" \
        --service-account="$SA" \
        --project="$PROJECT_ID" \
        --max-retries=0 \
        --task-timeout=14400s \
        --clear-secrets \
        --set-env-vars="GRIIDAI_COMPUTE_CPU=$CPU,GRIIDAI_COMPUTE_MEM_MIB=$MEM_MIB,GCS_HMAC_ACCESS_KEY=${GCS_HMAC_ACCESS_KEY},GCS_HMAC_SECRET_KEY=${GCS_HMAC_SECRET_KEY}" \
        --quiet &
done

# Wait for all background jobs to finish
echo "⏳ Waiting for all deployments to complete..."
wait

echo "✅ All 6 Cloud Run tiers for '$ENV' deployed successfully using image $SHA."
