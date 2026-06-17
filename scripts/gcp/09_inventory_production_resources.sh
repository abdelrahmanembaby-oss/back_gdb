#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"

load_config "${CONFIG_FILE}"
NAT_ROUTER_NAME="${NAT_ROUTER_NAME:-${NETWORK}-router}"
NAT_NAME="${NAT_NAME:-${NETWORK}-nat}"
require_vars \
  PROJECT_ID REGION ZONE NETWORK SUBNET MEMORYSTORE_INSTANCE ARTIFACT_REPO \
  RUNTIME_SA_NAME DEPLOYER_SA_NAME WORKER_NETWORK_TAG SQL_PRIVATE_RANGE_NAME \
  SQL_INSTANCE_NAME APP_ENV_SECRET WORKER_ENV_SECRET WEB_BUILD_ENV_SECRET \
  SQL_DB_PASSWORD_SECRET RUN_SERVICE_NAME WEB_SERVICE_NAME WORKER_VM_NAME \
  CELERY_LIGHT_WORKER_POOL_NAME CELERY_HEAVY_WORKER_POOL_NAME CELERY_BEAT_WORKER_POOL_NAME \
  FLOWER_SERVICE_NAME WIF_POOL_ID WIF_PROVIDER_ID GITHUB_OWNER GITHUB_REPO GITHUB_FRONTEND_REPO

set_project
set_runtime_service_account
set_deployer_service_account

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"

resource_status() {
  if "$@" >/dev/null 2>&1; then
    printf 'present'
  else
    printf 'missing'
  fi
}

print_row() {
  local scope="$1"
  local resource_type="$2"
  local resource_name="$3"
  local status="$4"

  printf '%-22s %-24s %-44s %s\n' "${scope}" "${resource_type}" "${resource_name}" "${status}"
}

peering_exists() {
  gcloud services vpc-peerings list \
    --network "${NETWORK}" \
    --service servicenetworking.googleapis.com \
    --format='value(peering)' | grep -q .
}

echo "Production resource inventory for project ${PROJECT_ID}"
echo
printf '%-22s %-24s %-44s %s\n' "Scope" "Type" "Name" "Status"
printf '%-22s %-24s %-44s %s\n' "----------------------" "------------------------" "--------------------------------------------" "--------"

print_row "vpc" "network" "${NETWORK}" \
  "$(resource_status gcloud compute networks describe "${NETWORK}")"
print_row "vpc" "subnet" "${SUBNET}" \
  "$(resource_status gcloud compute networks subnets describe "${SUBNET}" --region "${REGION}")"
print_row "vpc" "cloud-router" "${NAT_ROUTER_NAME}" \
  "$(resource_status gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}")"
print_row "vpc" "cloud-nat" "${NAT_NAME}" \
  "$(resource_status gcloud compute routers nats describe "${NAT_NAME}" --router "${NAT_ROUTER_NAME}" --region "${REGION}")"
print_row "vpc" "firewall-rule" "${WORKER_NETWORK_TAG}-allow-iap-ssh" \
  "$(resource_status gcloud compute firewall-rules describe "${WORKER_NETWORK_TAG}-allow-iap-ssh")"
print_row "vpc" "private-range" "${SQL_PRIVATE_RANGE_NAME}" \
  "$(resource_status gcloud compute addresses describe "${SQL_PRIVATE_RANGE_NAME}" --global)"
print_row "vpc" "service-peering" "servicenetworking.googleapis.com" \
  "$(resource_status peering_exists)"
print_row "vpc" "memorystore" "${MEMORYSTORE_INSTANCE}" \
  "$(resource_status gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}")"
print_row "vpc" "cloudsql" "${SQL_INSTANCE_NAME}" \
  "$(resource_status gcloud sql instances describe "${SQL_INSTANCE_NAME}")"
print_row "vpc" "compute-vm" "${WORKER_VM_NAME}" \
  "$(resource_status gcloud compute instances describe "${WORKER_VM_NAME}" --zone "${ZONE}")"
print_row "vpc-attached" "worker-pool" "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "$(resource_status gcloud beta run worker-pools describe "${CELERY_LIGHT_WORKER_POOL_NAME}" --region "${REGION}")"
print_row "vpc-attached" "worker-pool" "${CELERY_HEAVY_WORKER_POOL_NAME}" \
  "$(resource_status gcloud beta run worker-pools describe "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}")"
print_row "vpc-attached" "worker-pool" "${CELERY_BEAT_WORKER_POOL_NAME}" \
  "$(resource_status gcloud beta run worker-pools describe "${CELERY_BEAT_WORKER_POOL_NAME}" --region "${REGION}")"
print_row "vpc-attached" "cloud-run-api" "${RUN_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${RUN_SERVICE_NAME}" --region "${REGION}")"
print_row "vpc-attached" "cloud-run-flower" "${FLOWER_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${FLOWER_SERVICE_NAME}" --region "${REGION}")"

print_row "project" "cloud-run-frontend" "${WEB_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${WEB_SERVICE_NAME}" --region "${REGION}")"
print_row "project" "artifact-registry" "${ARTIFACT_REPO}" \
  "$(resource_status gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}")"
print_row "project" "secret" "${APP_ENV_SECRET}" \
  "$(resource_status gcloud secrets describe "${APP_ENV_SECRET}")"
print_row "project" "secret" "${WORKER_ENV_SECRET}" \
  "$(resource_status gcloud secrets describe "${WORKER_ENV_SECRET}")"
print_row "project" "secret" "${WEB_BUILD_ENV_SECRET}" \
  "$(resource_status gcloud secrets describe "${WEB_BUILD_ENV_SECRET}")"
print_row "project" "secret" "${SQL_DB_PASSWORD_SECRET}" \
  "$(resource_status gcloud secrets describe "${SQL_DB_PASSWORD_SECRET}")"
print_row "project" "service-account" "${RUNTIME_SA_EMAIL}" \
  "$(resource_status gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}")"
print_row "project" "service-account" "${DEPLOYER_SA_EMAIL}" \
  "$(resource_status gcloud iam service-accounts describe "${DEPLOYER_SA_EMAIL}")"
print_row "project" "wif-pool" "${WIF_POOL_ID}" \
  "$(resource_status gcloud iam workload-identity-pools describe "${WIF_POOL_ID}" --location global)"
print_row "project" "wif-provider" "${WIF_PROVIDER_ID}" \
  "$(resource_status gcloud iam workload-identity-pools providers describe "${WIF_PROVIDER_ID}" --location global --workload-identity-pool "${WIF_POOL_ID}")"

echo
echo "GitHub principal bindings expected:"
echo "  backend : principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_REPO}"
echo "  frontend: principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_FRONTEND_REPO}"
