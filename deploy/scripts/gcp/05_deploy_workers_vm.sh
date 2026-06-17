#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  PROJECT_ID REGION ZONE MEMORYSTORE_INSTANCE WORKER_ENV_SECRET RUNTIME_SA_NAME \
  WORKER_VM_NAME WORKER_MACHINE_TYPE WORKER_DISK_SIZE_GB WORKER_NETWORK_TAG \
  ARTIFACT_REPO IMAGE_TAG CELERY_LIGHT_CONCURRENCY \
  SQL_INSTANCE_NAME SQL_DATABASE_NAME SQL_DATABASE_USER SQL_DATABASE_PORT \
  SQL_DB_PASSWORD_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET DEPLOYMENT_BUCKET_NAME

set_project
set_runtime_service_account
set_image_refs
print_build_state_summary "workers" "workers / flower"
log_expected_image_ref "Celery worker" "${CELERY_IMAGE}"
log_expected_image_ref "Flower" "${FLOWER_IMAGE}"
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env
set_common_labels "worker-vm"
WORKER_INSTANCE_TAGS="${WORKER_NETWORK_TAG},$(sanitize_label_value "${ENVIRONMENT}")"
INTERNAL_TASK_UPDATE_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}")"

if ! gcloud compute instances describe "${WORKER_VM_NAME}" --zone "${ZONE}" >/dev/null 2>&1; then
  echo "Creating worker VM: ${WORKER_VM_NAME}"
  VM_CREATE_CMD=(
    gcloud compute instances create "${WORKER_VM_NAME}"
    --zone "${ZONE}"
    --machine-type "${WORKER_MACHINE_TYPE}"
    --tags "${WORKER_INSTANCE_TAGS}"
    --labels "${COMMON_LABELS}"
    --no-address
    --boot-disk-size "${WORKER_DISK_SIZE_GB}"
    --boot-disk-type "pd-balanced"
    --image-family "ubuntu-2204-lts"
    --image-project "ubuntu-os-cloud"
    --service-account "${RUNTIME_SA_EMAIL}"
    --scopes "https://www.googleapis.com/auth/cloud-platform"
  )

  if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
    VM_CREATE_CMD+=(--subnet "${ACTIVE_SUBNET}")
  else
    VM_CREATE_CMD+=(--network "${ACTIVE_NETWORK}")
  fi

  "${VM_CREATE_CMD[@]}"
fi

gcloud compute instances add-tags "${WORKER_VM_NAME}" \
  --zone "${ZONE}" \
  --tags "${WORKER_INSTANCE_TAGS}" \
  --quiet >/dev/null

gcloud compute instances add-labels "${WORKER_VM_NAME}" \
  --zone "${ZONE}" \
  --labels "${COMMON_LABELS}" \
  --quiet >/dev/null

TMP_RUNTIME_ENV="$(mktemp)"
trap 'rm -f "${TMP_RUNTIME_ENV}"' EXIT

append_runtime_env "${TMP_RUNTIME_ENV}" \
  "CELERY_IMAGE=${CELERY_IMAGE}" \
  "FLOWER_IMAGE=${FLOWER_IMAGE}" \
  "BATCH_JOB_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "BATCH_RUNNER_IMAGE_URI=${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/${RUNNER_IMAGE_NAME:-${APP_NAME}-runner}:${RUNNER_IMAGE_TAG:-latest}" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "REDIS_URL=${REDIS_URL}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "POSTGRES_HOST=${SQL_PRIVATE_IP}" \
  "POSTGRES_PORT=${POSTGRES_PORT}" \
  "POSTGRES_DB=${SQL_DATABASE_NAME}" \
  "POSTGRES_USER=${SQL_DATABASE_USER}" \
  "POSTGRES_PASSWORD=${SQL_DB_PASSWORD}" \
  "POSTGRES_URL=${POSTGRES_URL}" \
  "INTERNAL_TASK_UPDATE_TOKEN=${INTERNAL_TASK_UPDATE_TOKEN_VALUE}" \
  "SQL_INSTANCE_CONNECTION_NAME=${SQL_CONNECTION_NAME}" \
  "API_BASE_URL=${API_PUBLIC_BASE_URL:-}" \
  "CELERY_LIGHT_CONCURRENCY=${CELERY_LIGHT_CONCURRENCY}" \
  "GCS_BUCKET=${DEPLOYMENT_BUCKET_NAME}"

echo "Copying compose/runtime/setup files to worker VM..."
gcloud compute scp "${REPO_ROOT}/docker-compose.workers.yml" "${WORKER_VM_NAME}:/tmp/docker-compose.workers.yml" --zone "${ZONE}" --tunnel-through-iap
gcloud compute scp "${TMP_RUNTIME_ENV}" "${WORKER_VM_NAME}:/tmp/.env.runtime" --zone "${ZONE}" --tunnel-through-iap
gcloud compute scp "${REPO_ROOT}/scripts/gcp/worker_vm_setup.sh" "${WORKER_VM_NAME}:/tmp/worker_vm_setup.sh" --zone "${ZONE}" --tunnel-through-iap

echo "Running worker VM setup..."
gcloud compute ssh "${WORKER_VM_NAME}" --zone "${ZONE}" --command \
  "bash /tmp/worker_vm_setup.sh '${PROJECT_ID}' '${REGION}' '${WORKER_ENV_SECRET}' '/opt/griidai'" \
  --tunnel-through-iap

echo "Worker VM deployment complete."
echo "Redis endpoint in use: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP in use: ${SQL_PRIVATE_IP}"
echo "Worker VM expected Celery image tag: ${CELERY_IMAGE}"
echo "Worker VM expected Flower image tag: ${FLOWER_IMAGE}"
echo "Worker VM inspect command: gcloud compute ssh ${WORKER_VM_NAME} --zone ${ZONE} --tunnel-through-iap --command 'sudo docker ps --format \"table {{.Image}}\\t{{.Names}}\"'"
