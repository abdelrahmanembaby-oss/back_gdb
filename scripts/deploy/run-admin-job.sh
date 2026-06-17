#!/bin/bash
set -e

# Usage: ./scripts/deploy/run-admin-job.sh [optional_sha]
#
# Runs migrations + all seeds. Both are idempotent — safe to run on every deploy.
#
# Requires in .env (or exported in shell):
#   SQL_INSTANCE_CONNECTION_NAME  - e.g. assetrx-slr:us-east1:griidaidb
#   POSTGRES_URL                  - unix socket format:
#                                   postgresql://user:pass@/dbname?host=/cloudsql/PROJECT:REGION:INSTANCE
#   ADMIN_EMAIL                   - (optional) seeds admin user if set
#   ADMIN_PASSWORD                - (optional) seeds admin user if set
#   BACKFILL_LLM_USAGE_APPLY      - (optional) set to 1 to pass --apply to the backfill
#   BACKFILL_LLM_USAGE_BEFORE     - (optional) ISO timestamp passed as --before
#   BACKFILL_LLM_USAGE_LIMIT      - (optional) integer passed as --limit

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env"

if [[ -f "$ENV_FILE" ]]; then
    # Only load vars from .env that aren't already set in the environment
    while IFS='=' read -r key value || [[ -n "$key" ]]; do
        [[ "$key" =~ ^[[:space:]]*# ]] && continue
        [[ -z "$key" ]] && continue
        key="${key%%[[:space:]]*}"
        [[ -z "${!key+x}" ]] && export "$key=$value"
    done < "$ENV_FILE"
fi

IMAGE_TAG="${1:-latest}"

PROJECT_ID="assetrx-slr"
REGION="us-east1"
REPO="griidai-docker"
JOB_NAME="griidai-admin-job"
API_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/griidai-runner:${IMAGE_TAG}"
SA="griidai-backend-sa@${PROJECT_ID}.iam.gserviceaccount.com"

if [[ -z "${SQL_INSTANCE_CONNECTION_NAME:-}" ]]; then
    echo "❌ SQL_INSTANCE_CONNECTION_NAME is required (set in .env or shell)."
    exit 1
fi

if [[ -z "${POSTGRES_URL:-}" ]]; then
    echo "❌ POSTGRES_URL is required (set in .env or shell)."
    exit 1
fi

# Use ^|^ as delimiter so = signs inside POSTGRES_URL aren't misread as key-value separators
DEPLOY_ENV="^|^POSTGRES_URL=${POSTGRES_URL}"

if [[ -n "${ADMIN_EMAIL:-}" && -n "${ADMIN_PASSWORD:-}" ]]; then
    DEPLOY_ENV="${DEPLOY_ENV}|ADMIN_EMAIL=${ADMIN_EMAIL}|ADMIN_PASSWORD=${ADMIN_PASSWORD}"
else
    echo "⚠️  ADMIN_EMAIL or ADMIN_PASSWORD not set — admin user seed will be skipped."
fi

if [[ -n "${BACKFILL_LLM_USAGE_APPLY:-}" ]]; then
    DEPLOY_ENV="${DEPLOY_ENV}|BACKFILL_LLM_USAGE_APPLY=${BACKFILL_LLM_USAGE_APPLY}"
fi

if [[ -n "${BACKFILL_LLM_USAGE_BEFORE:-}" ]]; then
    DEPLOY_ENV="${DEPLOY_ENV}|BACKFILL_LLM_USAGE_BEFORE=${BACKFILL_LLM_USAGE_BEFORE}"
fi

if [[ -n "${BACKFILL_LLM_USAGE_LIMIT:-}" ]]; then
    DEPLOY_ENV="${DEPLOY_ENV}|BACKFILL_LLM_USAGE_LIMIT=${BACKFILL_LLM_USAGE_LIMIT}"
fi

echo "🔧 Deploying admin job: ${JOB_NAME} (image: griidai-runner:${IMAGE_TAG})"

gcloud run jobs deploy "${JOB_NAME}" \
    --image="${API_IMAGE}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --service-account="${SA}" \
    --set-cloudsql-instances="${SQL_INSTANCE_CONNECTION_NAME}" \
    --set-env-vars="${DEPLOY_ENV}" \
    --command="/app/scripts/bootstrap/admin_entrypoint.sh" \
    --max-retries=1 \
    --task-timeout=600s \
    --quiet

echo "🚀 Executing admin job..."

gcloud run jobs execute "${JOB_NAME}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --wait

echo "✅ Admin job complete."
