#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"
EXECUTE_FLAG="${2:-}"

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

RUNTIME_ROLES=(
  roles/artifactregistry.reader
  roles/logging.logWriter
  roles/monitoring.metricWriter
  roles/cloudtrace.agent
  roles/secretmanager.secretAccessor
)

DEPLOYER_ROLES=(
  roles/artifactregistry.writer
  roles/run.admin
  roles/compute.instanceAdmin.v1
  roles/compute.osAdminLogin
  roles/iap.tunnelResourceAccessor
  roles/secretmanager.secretAccessor
)

resource_exists() {
  if "$@" >/dev/null 2>&1; then
    return 0
  fi

  return 1
}

delete_if_exists() {
  local description="$1"
  shift

  if resource_exists "$@"; then
    echo "Deleting ${description}"
    return 0
  fi

  echo "Skipping ${description}; not found"
  return 1
}

wait_until_missing() {
  local description="$1"
  shift
  local attempts=30

  while resource_exists "$@"; do
    attempts=$((attempts - 1))
    if [[ "${attempts}" -le 0 ]]; then
      echo "Timed out waiting for ${description} to be deleted"
      exit 1
    fi
    sleep 10
  done
}

peering_exists() {
  gcloud services vpc-peerings list \
    --network "${NETWORK}" \
    --service servicenetworking.googleapis.com \
    --format='value(peering)' | grep -q .
}

if [[ "${EXECUTE_FLAG}" != "--execute" ]]; then
  echo "This script deletes the GriidAi production resources created by the deployment scripts."
  echo "No changes were made."
  echo
  echo "Review the inventory first:"
  echo "  bash scripts/gcp/09_inventory_production_resources.sh ${CONFIG_FILE}"
  echo
  echo "Run the cleanup when ready:"
  echo "  bash scripts/gcp/10_cleanup_production_resources.sh ${CONFIG_FILE} --execute"
  exit 0
fi

set_project
set_runtime_service_account
set_deployer_service_account

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
BACKEND_PRINCIPAL="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_REPO}"
FRONTEND_PRINCIPAL="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_FRONTEND_REPO}"

echo "Starting production cleanup for project ${PROJECT_ID}"
echo

if delete_if_exists "frontend Cloud Run service ${WEB_SERVICE_NAME}" \
  gcloud run services describe "${WEB_SERVICE_NAME}" --region "${REGION}"; then
  gcloud run services delete "${WEB_SERVICE_NAME}" --region "${REGION}" --quiet
fi

if delete_if_exists "API Cloud Run service ${RUN_SERVICE_NAME}" \
  gcloud run services describe "${RUN_SERVICE_NAME}" --region "${REGION}"; then
  gcloud run services delete "${RUN_SERVICE_NAME}" --region "${REGION}" --quiet
fi

if delete_if_exists "Flower Cloud Run service ${FLOWER_SERVICE_NAME}" \
  gcloud run services describe "${FLOWER_SERVICE_NAME}" --region "${REGION}"; then
  gcloud run services delete "${FLOWER_SERVICE_NAME}" --region "${REGION}" --quiet
fi

if delete_if_exists "worker VM ${WORKER_VM_NAME}" \
  gcloud compute instances describe "${WORKER_VM_NAME}" --zone "${ZONE}"; then
  gcloud compute instances delete "${WORKER_VM_NAME}" --zone "${ZONE}" --quiet
fi

for worker_pool_name in \
  "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "${CELERY_HEAVY_WORKER_POOL_NAME}" \
  "${CELERY_BEAT_WORKER_POOL_NAME}"; do
  if delete_if_exists "worker pool ${worker_pool_name}" \
    gcloud beta run worker-pools describe "${worker_pool_name}" --region "${REGION}"; then
    gcloud beta run worker-pools delete "${worker_pool_name}" --region "${REGION}" --quiet
  fi
done

if delete_if_exists "Memorystore instance ${MEMORYSTORE_INSTANCE}" \
  gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}"; then
  gcloud redis instances delete "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --quiet
fi

if delete_if_exists "Cloud SQL instance ${SQL_INSTANCE_NAME}" \
  gcloud sql instances describe "${SQL_INSTANCE_NAME}"; then
  gcloud sql instances delete "${SQL_INSTANCE_NAME}" --quiet
  wait_until_missing "Cloud SQL instance ${SQL_INSTANCE_NAME}" \
    gcloud sql instances describe "${SQL_INSTANCE_NAME}"
fi

if delete_if_exists "service networking peering for ${NETWORK}" peering_exists; then
  gcloud services vpc-peerings delete \
    --service servicenetworking.googleapis.com \
    --network "${NETWORK}" \
    --quiet
fi

if delete_if_exists "private service range ${SQL_PRIVATE_RANGE_NAME}" \
  gcloud compute addresses describe "${SQL_PRIVATE_RANGE_NAME}" --global; then
  gcloud compute addresses delete "${SQL_PRIVATE_RANGE_NAME}" --global --quiet
fi

if delete_if_exists "Cloud NAT ${NAT_NAME}" \
  gcloud compute routers nats describe "${NAT_NAME}" --router "${NAT_ROUTER_NAME}" --region "${REGION}"; then
  gcloud compute routers nats delete "${NAT_NAME}" \
    --router "${NAT_ROUTER_NAME}" \
    --region "${REGION}" \
    --quiet
fi

if delete_if_exists "Cloud Router ${NAT_ROUTER_NAME}" \
  gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}"; then
  gcloud compute routers delete "${NAT_ROUTER_NAME}" \
    --region "${REGION}" \
    --quiet
fi

if delete_if_exists "worker SSH firewall rule ${WORKER_NETWORK_TAG}-allow-iap-ssh" \
  gcloud compute firewall-rules describe "${WORKER_NETWORK_TAG}-allow-iap-ssh"; then
  gcloud compute firewall-rules delete "${WORKER_NETWORK_TAG}-allow-iap-ssh" --quiet
fi

if delete_if_exists "subnet ${SUBNET}" \
  gcloud compute networks subnets describe "${SUBNET}" --region "${REGION}"; then
  gcloud compute networks subnets delete "${SUBNET}" --region "${REGION}" --quiet
fi

if delete_if_exists "VPC network ${NETWORK}" \
  gcloud compute networks describe "${NETWORK}"; then
  gcloud compute networks delete "${NETWORK}" --quiet
fi

if delete_if_exists "Artifact Registry repo ${ARTIFACT_REPO}" \
  gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}"; then
  gcloud artifacts repositories delete "${ARTIFACT_REPO}" --location "${REGION}" --quiet
fi

if resource_exists gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}"; then
  for role in "${RUNTIME_ROLES[@]}"; do
    gcloud projects remove-iam-policy-binding "${PROJECT_ID}" \
      --member "serviceAccount:${RUNTIME_SA_EMAIL}" \
      --role "${role}" \
      --quiet >/dev/null 2>&1 || true
  done
fi

if resource_exists gcloud iam service-accounts describe "${DEPLOYER_SA_EMAIL}"; then
  for role in "${DEPLOYER_ROLES[@]}"; do
    gcloud projects remove-iam-policy-binding "${PROJECT_ID}" \
      --member "serviceAccount:${DEPLOYER_SA_EMAIL}" \
      --role "${role}" \
      --quiet >/dev/null 2>&1 || true
  done
fi

if resource_exists gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}" && \
   resource_exists gcloud iam service-accounts describe "${DEPLOYER_SA_EMAIL}"; then
  gcloud iam service-accounts remove-iam-policy-binding "${RUNTIME_SA_EMAIL}" \
    --member "serviceAccount:${DEPLOYER_SA_EMAIL}" \
    --role "roles/iam.serviceAccountUser" \
    --quiet >/dev/null 2>&1 || true

  gcloud iam service-accounts remove-iam-policy-binding "${DEPLOYER_SA_EMAIL}" \
    --member "${BACKEND_PRINCIPAL}" \
    --role "roles/iam.workloadIdentityUser" \
    --quiet >/dev/null 2>&1 || true

  gcloud iam service-accounts remove-iam-policy-binding "${DEPLOYER_SA_EMAIL}" \
    --member "${FRONTEND_PRINCIPAL}" \
    --role "roles/iam.workloadIdentityUser" \
    --quiet >/dev/null 2>&1 || true
fi

if delete_if_exists "Workload Identity provider ${WIF_PROVIDER_ID}" \
  gcloud iam workload-identity-pools providers describe "${WIF_PROVIDER_ID}" --location global --workload-identity-pool "${WIF_POOL_ID}"; then
  gcloud iam workload-identity-pools providers delete "${WIF_PROVIDER_ID}" \
    --location global \
    --workload-identity-pool "${WIF_POOL_ID}" \
    --quiet
fi

if delete_if_exists "Workload Identity pool ${WIF_POOL_ID}" \
  gcloud iam workload-identity-pools describe "${WIF_POOL_ID}" --location global; then
  gcloud iam workload-identity-pools delete "${WIF_POOL_ID}" --location global --quiet
fi

if delete_if_exists "deployer service account ${DEPLOYER_SA_EMAIL}" \
  gcloud iam service-accounts describe "${DEPLOYER_SA_EMAIL}"; then
  gcloud iam service-accounts delete "${DEPLOYER_SA_EMAIL}" --quiet
fi

if delete_if_exists "runtime service account ${RUNTIME_SA_EMAIL}" \
  gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}"; then
  gcloud iam service-accounts delete "${RUNTIME_SA_EMAIL}" --quiet
fi

for secret_name in \
  "${APP_ENV_SECRET}" \
  "${WORKER_ENV_SECRET}" \
  "${WEB_BUILD_ENV_SECRET}" \
  "${SQL_DB_PASSWORD_SECRET}"; do
  if delete_if_exists "Secret Manager secret ${secret_name}" \
    gcloud secrets describe "${secret_name}"; then
    gcloud secrets delete "${secret_name}" --quiet
  fi
done

echo
echo "Production cleanup complete."
echo "APIs enabled by bootstrap were intentionally left enabled."
