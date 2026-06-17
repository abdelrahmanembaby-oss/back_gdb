#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION ZONE SUBNET MEMORYSTORE_INSTANCE WORKER_ENV_SECRET \
  RUNTIME_SA_NAME WORKER_VM_NAME WORKER_MACHINE_TYPE WORKER_DISK_SIZE_GB WORKER_NETWORK_TAG \
  ARTIFACT_REPO IMAGE_TAG CELERY_LIGHT_CONCURRENCY CELERY_HEAVY_CONCURRENCY \
  SQL_INSTANCE_NAME SQL_DATABASE_NAME SQL_DATABASE_USER SQL_DATABASE_PORT SQL_DB_PASSWORD_SECRET

set_project
set_runtime_service_account
set_image_refs
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env

if ! gcloud compute instances describe "${WORKER_VM_NAME}" --zone "${ZONE}" >/dev/null 2>&1; then
  echo "Creating worker VM: ${WORKER_VM_NAME}"
  gcloud compute instances create "${WORKER_VM_NAME}" \
    --zone "${ZONE}" \
    --machine-type "${WORKER_MACHINE_TYPE}" \
    --subnet "${SUBNET}" \
    --tags "${WORKER_NETWORK_TAG}" \
    --no-address \
    --boot-disk-size "${WORKER_DISK_SIZE_GB}" \
    --boot-disk-type "pd-balanced" \
    --image-family "ubuntu-2204-lts" \
    --image-project "ubuntu-os-cloud" \
    --service-account "${RUNTIME_SA_EMAIL}" \
    --scopes "https://www.googleapis.com/auth/cloud-platform"
else
  echo "Worker VM already exists: ${WORKER_VM_NAME}"
fi

gcloud compute instances add-tags "${WORKER_VM_NAME}" \
  --zone "${ZONE}" \
  --tags "${WORKER_NETWORK_TAG}" \
  --quiet >/dev/null

TMP_RUNTIME_ENV="$(mktemp)"
trap 'rm -f "${TMP_RUNTIME_ENV}"' EXIT

append_runtime_env "${TMP_RUNTIME_ENV}" \
  "CELERY_IMAGE=${CELERY_IMAGE}" \
  "FLOWER_IMAGE=${FLOWER_IMAGE}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "POSTGRES_HOST=${SQL_PRIVATE_IP}" \
  "POSTGRES_PORT=${POSTGRES_PORT}" \
  "POSTGRES_DB=${SQL_DATABASE_NAME}" \
  "POSTGRES_USER=${SQL_DATABASE_USER}" \
  "POSTGRES_PASSWORD=${SQL_DB_PASSWORD}" \
  "POSTGRES_URL=${POSTGRES_URL}" \
  "SQL_INSTANCE_CONNECTION_NAME=${SQL_CONNECTION_NAME}" \
  "CELERY_LIGHT_CONCURRENCY=${CELERY_LIGHT_CONCURRENCY}" \
  "CELERY_HEAVY_CONCURRENCY=${CELERY_HEAVY_CONCURRENCY}"

echo "Copying compose/runtime/setup files to worker VM..."
gcloud compute scp "${REPO_ROOT}/docker-compose.workers.yml" "${WORKER_VM_NAME}:/tmp/docker-compose.workers.yml" --zone "${ZONE}" --tunnel-through-iap
gcloud compute scp "${TMP_RUNTIME_ENV}" "${WORKER_VM_NAME}:/tmp/.env.runtime" --zone "${ZONE}" --tunnel-through-iap
gcloud compute scp "${SCRIPT_DIR}/worker_vm_setup.sh" "${WORKER_VM_NAME}:/tmp/worker_vm_setup.sh" --zone "${ZONE}" --tunnel-through-iap

echo "Running worker VM setup..."
gcloud compute ssh "${WORKER_VM_NAME}" --zone "${ZONE}" --command \
  "bash /tmp/worker_vm_setup.sh '${PROJECT_ID}' '${REGION}' '${WORKER_ENV_SECRET}' '/opt/griidai'" \
  --tunnel-through-iap

echo "Worker VM deployment complete."
echo "Redis endpoint in use: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP in use: ${SQL_PRIVATE_IP}"
