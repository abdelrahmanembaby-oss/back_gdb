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
  PROJECT_ID REGION ZONE NETWORK SUBNET SUBNET_CIDR MEMORYSTORE_INSTANCE \
  MEMORYSTORE_SIZE_GB MEMORYSTORE_TIER ARTIFACT_REPO RUNTIME_SA_NAME \
  APP_ENV_SECRET WORKER_ENV_SECRET WORKER_NETWORK_TAG \
  SQL_PRIVATE_RANGE_NAME SQL_PRIVATE_RANGE_PREFIX_LENGTH SQL_INSTANCE_NAME \
  SQL_DATABASE_VERSION SQL_EDITION SQL_STORAGE_SIZE_GB SQL_DATABASE_NAME \
  SQL_DATABASE_USER SQL_DB_PASSWORD_SECRET WEB_BUILD_ENV_SECRET

set_runtime_service_account

echo "Using project: ${PROJECT_ID}"
set_project

echo "Enabling required APIs..."
gcloud services enable \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  compute.googleapis.com \
  iam.googleapis.com \
  iap.googleapis.com \
  logging.googleapis.com \
  monitoring.googleapis.com \
  redis.googleapis.com \
  servicenetworking.googleapis.com \
  sqladmin.googleapis.com \
  run.googleapis.com \
  secretmanager.googleapis.com \
  iamcredentials.googleapis.com \
  sts.googleapis.com

if ! gcloud compute networks describe "${NETWORK}" >/dev/null 2>&1; then
  echo "Creating VPC network: ${NETWORK}"
  gcloud compute networks create "${NETWORK}" --subnet-mode=custom
else
  echo "VPC network already exists: ${NETWORK}"
fi

if ! gcloud compute networks subnets describe "${SUBNET}" --region "${REGION}" >/dev/null 2>&1; then
  echo "Creating subnet: ${SUBNET}"
  gcloud compute networks subnets create "${SUBNET}" \
    --network="${NETWORK}" \
    --region="${REGION}" \
    --range="${SUBNET_CIDR}" \
    --enable-private-ip-google-access \
    --enable-flow-logs
else
  echo "Subnet already exists: ${SUBNET}"
  gcloud compute networks subnets update "${SUBNET}" \
    --region "${REGION}" \
    --enable-private-ip-google-access >/dev/null
  gcloud compute networks subnets update "${SUBNET}" \
    --region "${REGION}" \
    --enable-flow-logs >/dev/null
fi

if ! gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}" >/dev/null 2>&1; then
  echo "Creating Cloud Router: ${NAT_ROUTER_NAME}"
  gcloud compute routers create "${NAT_ROUTER_NAME}" \
    --network "${NETWORK}" \
    --region "${REGION}"
else
  echo "Cloud Router already exists: ${NAT_ROUTER_NAME}"
fi

if ! gcloud compute routers nats describe "${NAT_NAME}" \
  --router "${NAT_ROUTER_NAME}" \
  --region "${REGION}" >/dev/null 2>&1; then
  echo "Creating Cloud NAT: ${NAT_NAME}"
  gcloud compute routers nats create "${NAT_NAME}" \
    --router "${NAT_ROUTER_NAME}" \
    --router-region "${REGION}" \
    --nat-custom-subnet-ip-ranges "${SUBNET}" \
    --auto-allocate-nat-external-ips
else
  echo "Cloud NAT already exists: ${NAT_NAME}"
fi

if ! gcloud compute firewall-rules describe "${WORKER_NETWORK_TAG}-allow-iap-ssh" >/dev/null 2>&1; then
  echo "Creating firewall rule for IAP SSH access..."
  gcloud compute firewall-rules create "${WORKER_NETWORK_TAG}-allow-iap-ssh" \
    --network "${NETWORK}" \
    --allow tcp:22 \
    --source-ranges "35.235.240.0/20" \
    --target-tags "${WORKER_NETWORK_TAG}"
fi

if ! gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}" >/dev/null 2>&1; then
  echo "Creating Artifact Registry repo: ${ARTIFACT_REPO}"
  gcloud artifacts repositories create "${ARTIFACT_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="GriidAi production container images"
else
  echo "Artifact Registry repo already exists: ${ARTIFACT_REPO}"
fi

if ! gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}" >/dev/null 2>&1; then
  echo "Creating runtime service account: ${RUNTIME_SA_EMAIL}"
  gcloud iam service-accounts create "${RUNTIME_SA_NAME}" \
    --display-name="GriidAi Runtime Service Account"
else
  echo "Runtime service account already exists: ${RUNTIME_SA_EMAIL}"
fi

echo "Granting IAM roles to runtime service account..."
roles=(
  roles/artifactregistry.reader
  roles/logging.logWriter
  roles/monitoring.metricWriter
  roles/cloudtrace.agent
  roles/secretmanager.secretAccessor
)

for role in "${roles[@]}"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="${role}" \
    --quiet >/dev/null
  echo "  granted ${role}"
done

ensure_secret_exists "${SQL_DB_PASSWORD_SECRET}" "change-me-to-a-strong-password"
ensure_service_networking

if ! gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" >/dev/null 2>&1; then
  echo "Creating Memorystore instance: ${MEMORYSTORE_INSTANCE}"
  gcloud redis instances create "${MEMORYSTORE_INSTANCE}" \
    --size="${MEMORYSTORE_SIZE_GB}" \
    --region="${REGION}" \
    --redis-version="redis_7_0" \
    --network="${NETWORK}" \
    --tier="${MEMORYSTORE_TIER}"
else
  echo "Memorystore already exists: ${MEMORYSTORE_INSTANCE}"
fi

if ! gcloud sql instances describe "${SQL_INSTANCE_NAME}" >/dev/null 2>&1; then
  echo "Creating Cloud SQL instance: ${SQL_INSTANCE_NAME}"
  SQL_CREATE_CMD=(
    gcloud sql instances create "${SQL_INSTANCE_NAME}"
    --database-version "${SQL_DATABASE_VERSION}"
    --region "${REGION}"
    --storage-size "${SQL_STORAGE_SIZE_GB}"
    --storage-type SSD
    --availability-type zonal
    --network "projects/${PROJECT_ID}/global/networks/${NETWORK}"
    --no-assign-ip
    --edition "${SQL_EDITION}"
  )

  if [[ "${SQL_EDITION}" == "ENTERPRISE_PLUS" ]]; then
    require_vars SQL_TIER
    SQL_CREATE_CMD+=(--tier "${SQL_TIER}")
  else
    require_vars SQL_CPU SQL_MEMORY_MB
    SQL_CREATE_CMD+=(--cpu "${SQL_CPU}" --memory "${SQL_MEMORY_MB}MB")
  fi

  "${SQL_CREATE_CMD[@]}"
else
  echo "Cloud SQL instance already exists: ${SQL_INSTANCE_NAME}"
fi

if ! gcloud sql databases describe "${SQL_DATABASE_NAME}" --instance "${SQL_INSTANCE_NAME}" >/dev/null 2>&1; then
  echo "Creating Cloud SQL database: ${SQL_DATABASE_NAME}"
  gcloud sql databases create "${SQL_DATABASE_NAME}" --instance "${SQL_INSTANCE_NAME}"
else
  echo "Cloud SQL database already exists: ${SQL_DATABASE_NAME}"
fi

SQL_DB_PASSWORD="$(gcloud secrets versions access latest --secret "${SQL_DB_PASSWORD_SECRET}")"

if gcloud sql users list --instance "${SQL_INSTANCE_NAME}" --format='value(name)' | grep -qx "${SQL_DATABASE_USER}"; then
  echo "Updating Cloud SQL user password: ${SQL_DATABASE_USER}"
  gcloud sql users set-password "${SQL_DATABASE_USER}" \
    --instance "${SQL_INSTANCE_NAME}" \
    --password "${SQL_DB_PASSWORD}"
else
  echo "Creating Cloud SQL user: ${SQL_DATABASE_USER}"
  gcloud sql users create "${SQL_DATABASE_USER}" \
    --instance "${SQL_INSTANCE_NAME}" \
    --password "${SQL_DB_PASSWORD}"
fi

ensure_secret_exists "${APP_ENV_SECRET}" "APP_NAME=griidai-api"
ensure_secret_exists "${WORKER_ENV_SECRET}" "CELERY_APP=app.core.celery.celery_app"
ensure_secret_exists "${WEB_BUILD_ENV_SECRET}" "VITE_MAPBOX_API_KEY=change-me"

MEMORYSTORE_HOST="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(host)')"
MEMORYSTORE_PORT="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(port)')"
SQL_PRIVATE_IP="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(ipAddresses[0].ipAddress)')"

echo

echo "Bootstrap complete."
echo "Runtime SA: ${RUNTIME_SA_EMAIL}"
echo "Memorystore endpoint: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP: ${SQL_PRIVATE_IP}"
echo "Cloud NAT: ${NAT_NAME} via router ${NAT_ROUTER_NAME}"
echo "Secrets ensured: ${APP_ENV_SECRET}, ${WORKER_ENV_SECRET}"
