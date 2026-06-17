#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION ZONE DEPLOYMENT_BUCKET_NAME ARTIFACT_REPO \
  RUNTIME_SA_NAME APP_ENV_SECRET WORKER_ENV_SECRET \
  WEB_BUILD_ENV_SECRET FLOWER_BASIC_AUTH_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET VECTOR_API_KEYS_SECRET \
  VECTOR_BUCKET_SECRET RASTER_API_KEYS_SECRET RASTER_BUCKET_SECRET \
  SQL_PRIVATE_RANGE_NAME SQL_PRIVATE_RANGE_PREFIX_LENGTH SQL_INSTANCE_NAME \
  SQL_DATABASE_VERSION SQL_EDITION SQL_STORAGE_SIZE_GB SQL_DATABASE_NAME \
  SQL_DATABASE_USER SQL_DB_PASSWORD_SECRET MEMORYSTORE_INSTANCE MEMORYSTORE_SIZE_GB \
  MEMORYSTORE_TIER WORKER_NETWORK_TAG

set_project
set_runtime_service_account
set_runtime_service_account_metadata

SECRET_VALUES_FILE_PATH="$(resolve_config_path "${SECRET_VALUES_FILE:-}")"

echo "Using project: ${PROJECT_ID}"
echo "Environment: ${ENVIRONMENT}"
echo "Network mode: ${NETWORK_MODE} (${ACTIVE_NETWORK}${ACTIVE_SUBNET:+/${ACTIVE_SUBNET}})"
set_common_labels "bucket"

echo "Enabling required APIs..."
gcloud services enable \
  artifactregistry.googleapis.com \
  batch.googleapis.com \
  cloudbuild.googleapis.com \
  compute.googleapis.com \
  cloudresourcemanager.googleapis.com \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  iap.googleapis.com \
  logging.googleapis.com \
  monitoring.googleapis.com \
  redis.googleapis.com \
  run.googleapis.com \
  secretmanager.googleapis.com \
  servicenetworking.googleapis.com \
  sqladmin.googleapis.com \
  sts.googleapis.com \
  storage.googleapis.com

if is_true "${USE_CUSTOM_VPC}"; then
  if ! gcloud compute networks describe "${ACTIVE_NETWORK}" >/dev/null 2>&1; then
    echo "Creating VPC network: ${ACTIVE_NETWORK}"
    gcloud compute networks create "${ACTIVE_NETWORK}" --subnet-mode=custom
  else
    echo "VPC network already exists: ${ACTIVE_NETWORK}"
  fi

  if ! gcloud compute networks subnets describe "${ACTIVE_SUBNET}" --region "${REGION}" >/dev/null 2>&1; then
    echo "Creating subnet: ${ACTIVE_SUBNET}"
    gcloud compute networks subnets create "${ACTIVE_SUBNET}" \
      --network "${ACTIVE_NETWORK}" \
      --region "${REGION}" \
      --range "${SUBNET_CIDR}" \
      --enable-private-ip-google-access \
      --enable-flow-logs
  else
    echo "Subnet already exists: ${ACTIVE_SUBNET}"
    gcloud compute networks subnets update "${ACTIVE_SUBNET}" \
      --region "${REGION}" \
      --enable-private-ip-google-access >/dev/null
    gcloud compute networks subnets update "${ACTIVE_SUBNET}" \
      --region "${REGION}" \
      --enable-flow-logs >/dev/null
  fi

  ensure_service_networking
else
  echo "Using existing VPC network: ${ACTIVE_NETWORK}"
  gcloud compute networks describe "${ACTIVE_NETWORK}" >/dev/null
  if [[ -n "${ACTIVE_SUBNET}" ]]; then
    gcloud compute networks subnets describe "${ACTIVE_SUBNET}" --region "${REGION}" >/dev/null
  fi
  ensure_service_networking
fi

if should_manage_nat_gateway; then
  if [[ -z "${ACTIVE_SUBNET:-}" ]]; then
    echo "Cloud NAT requires an ACTIVE_SUBNET. Set DEFAULT_VPC_SUBNET when USE_CUSTOM_VPC=false."
    exit 1
  fi

  if ! gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}" >/dev/null 2>&1; then
    echo "Creating Cloud Router: ${NAT_ROUTER_NAME}"
    gcloud compute routers create "${NAT_ROUTER_NAME}" \
      --network "${ACTIVE_NETWORK}" \
      --region "${REGION}"
  fi

  if ! gcloud compute routers nats describe "${NAT_NAME}" \
    --router "${NAT_ROUTER_NAME}" \
    --region "${REGION}" >/dev/null 2>&1; then
    echo "Creating Cloud NAT: ${NAT_NAME}"
    gcloud compute routers nats create "${NAT_NAME}" \
      --router "${NAT_ROUTER_NAME}" \
      --router-region "${REGION}" \
      --nat-custom-subnet-ip-ranges "${ACTIVE_SUBNET}" \
      --auto-allocate-nat-external-ips
  fi
fi

if ! gcloud compute firewall-rules describe "${WORKER_NETWORK_TAG}-allow-iap-ssh" >/dev/null 2>&1; then
  echo "Creating firewall rule for IAP SSH access..."
  gcloud compute firewall-rules create "${WORKER_NETWORK_TAG}-allow-iap-ssh" \
    --network "${ACTIVE_NETWORK}" \
    --allow tcp:22 \
    --source-ranges "35.235.240.0/20" \
    --target-tags "${WORKER_NETWORK_TAG}"
fi

echo "Ensuring deployment bucket exists: gs://${DEPLOYMENT_BUCKET_NAME}"
ensure_bucket_exists

set_common_labels "artifact-registry"
if ! gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}" >/dev/null 2>&1; then
  echo "Creating Artifact Registry repo: ${ARTIFACT_REPO}"
  gcloud artifacts repositories create "${ARTIFACT_REPO}" \
    --repository-format=docker \
    --location "${REGION}" \
    --labels "${COMMON_LABELS}" \
    --description="GriidAI ${ENVIRONMENT} deployment images"
fi

ensure_service_account "${RUNTIME_SA_NAME}" "${RUNTIME_SA_DISPLAY_NAME}" "${RUNTIME_SA_DESCRIPTION}"

echo "Granting runtime project roles..."
for role in \
  roles/batch.agentReporter \
  roles/artifactregistry.reader \
  roles/batch.jobsEditor \
  roles/logging.logWriter \
  roles/monitoring.metricWriter \
  roles/cloudtrace.agent \
  roles/run.jobsExecutorWithOverrides \
  roles/secretmanager.secretAccessor; do
  grant_project_role "serviceAccount:${RUNTIME_SA_EMAIL}" "${role}"
done

echo "Granting runtime service account self-actAs for Batch jobs..."
gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA_EMAIL}" \
  --member "serviceAccount:${RUNTIME_SA_EMAIL}" \
  --role "roles/iam.serviceAccountUser" >/dev/null

echo "Granting runtime service account self Token Creator for IAM signing..."
gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA_EMAIL}" \
  --member "serviceAccount:${RUNTIME_SA_EMAIL}" \
  --role "roles/iam.serviceAccountTokenCreator" >/dev/null

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  grant_project_role "serviceAccount:${RUNTIME_SA_EMAIL}" "roles/monitoring.viewer"
  grant_project_role "serviceAccount:${RUNTIME_SA_EMAIL}" "roles/secretmanager.admin"
fi

echo "Granting bucket access..."
grant_bucket_role "${DEPLOYMENT_BUCKET_NAME}" "serviceAccount:${RUNTIME_SA_EMAIL}" "roles/storage.objectAdmin"

set_common_labels "secret-sql-password"
ensure_secret_exists "${SQL_DB_PASSWORD_SECRET}" "change-me-to-a-strong-password" "${COMMON_LABELS}"
set_common_labels "secret-app-env"
ensure_secret_exists "${APP_ENV_SECRET}" "APP_ENV=production" "${COMMON_LABELS}"
set_common_labels "secret-worker-env"
ensure_secret_exists "${WORKER_ENV_SECRET}" "CELERY_RESULT_EXPIRES=86400" "${COMMON_LABELS}"
set_common_labels "secret-web-env"
ensure_secret_exists "${WEB_BUILD_ENV_SECRET}" "VITE_MAPBOX_API_KEY=change-me" "${COMMON_LABELS}"
set_common_labels "secret-flower-auth"
ensure_secret_exists "${FLOWER_BASIC_AUTH_SECRET}" "admin:change-me" "${COMMON_LABELS}"
set_common_labels "secret-internal-task-update-token"
ensure_secret_exists "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}" "replace-me" "${COMMON_LABELS}"
set_common_labels "secret-vector-api-keys"
ensure_secret_exists "${VECTOR_API_KEYS_SECRET}" "replace-me" "${COMMON_LABELS}"
set_common_labels "secret-vector-bucket"
ensure_secret_exists "${VECTOR_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}" "${COMMON_LABELS}"
set_common_labels "secret-raster-api-keys"
ensure_secret_exists "${RASTER_API_KEYS_SECRET}" "replace-me" "${COMMON_LABELS}"
set_common_labels "secret-raster-bucket"
ensure_secret_exists "${RASTER_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}" "${COMMON_LABELS}"

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  require_vars \
    PROMETHEUS_METRICS_TOKEN_SECRET PROMETHEUS_API_CONFIG_SECRET \
    PROMETHEUS_FLOWER_CONFIG_SECRET GRAFANA_ADMIN_PASSWORD_SECRET

  set_common_labels "secret-prometheus-metrics-token"
  ensure_secret_exists "${PROMETHEUS_METRICS_TOKEN_SECRET}" "replace-me" "${COMMON_LABELS}"
  set_common_labels "secret-run-monitoring-api"
  ensure_secret_exists "${PROMETHEUS_API_CONFIG_SECRET}" "placeholder" "${COMMON_LABELS}"
  set_common_labels "secret-run-monitoring-flower"
  ensure_secret_exists "${PROMETHEUS_FLOWER_CONFIG_SECRET}" "placeholder" "${COMMON_LABELS}"
  set_common_labels "secret-grafana-admin-password"
  ensure_secret_exists "${GRAFANA_ADMIN_PASSWORD_SECRET}" "change-me" "${COMMON_LABELS}"
fi

if [[ -n "${SECRET_VALUES_FILE_PATH}" && -f "${SECRET_VALUES_FILE_PATH}" ]]; then
  # shellcheck disable=SC1090
  source "${SECRET_VALUES_FILE_PATH}"

  if [[ -n "${SQL_DB_PASSWORD_VALUE:-}" ]]; then
    set_common_labels "secret-sql-password"
    upsert_secret_value "${SQL_DB_PASSWORD_SECRET}" "${SQL_DB_PASSWORD_VALUE}" "${COMMON_LABELS}"
  fi

  if [[ -n "${INTERNAL_TASK_UPDATE_TOKEN_VALUE:-}" ]]; then
    set_common_labels "secret-internal-task-update-token"
    upsert_secret_value "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}" "${INTERNAL_TASK_UPDATE_TOKEN_VALUE}" "${COMMON_LABELS}"
  fi

  if is_true "${OBSERVABILITY_ENABLED:-false}" && [[ -n "${PROMETHEUS_METRICS_TOKEN_VALUE:-}" ]]; then
    set_common_labels "secret-prometheus-metrics-token"
    upsert_secret_value "${PROMETHEUS_METRICS_TOKEN_SECRET}" "${PROMETHEUS_METRICS_TOKEN_VALUE}" "${COMMON_LABELS}"
  fi

  if is_true "${OBSERVABILITY_ENABLED:-false}" && [[ -n "${GRAFANA_ADMIN_PASSWORD_VALUE:-}" ]]; then
    set_common_labels "secret-grafana-admin-password"
    upsert_secret_value "${GRAFANA_ADMIN_PASSWORD_SECRET}" "${GRAFANA_ADMIN_PASSWORD_VALUE}" "${COMMON_LABELS}"
  fi
fi

upsert_secret_value "${VECTOR_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}"
upsert_secret_value "${RASTER_BUCKET_SECRET}" "${DEPLOYMENT_BUCKET_NAME}"

set_common_labels "memorystore"
if ! gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" >/dev/null 2>&1; then
  echo "Creating Memorystore instance: ${MEMORYSTORE_INSTANCE}"
  gcloud redis instances create "${MEMORYSTORE_INSTANCE}" \
    --size "${MEMORYSTORE_SIZE_GB}" \
    --region "${REGION}" \
    --redis-version "redis_7_0" \
    --network "${ACTIVE_NETWORK}" \
    --labels "${COMMON_LABELS}" \
    --tier "${MEMORYSTORE_TIER}"
else
  echo "Memorystore already exists: ${MEMORYSTORE_INSTANCE}"
fi

set_common_labels "cloudsql"
if ! gcloud sql instances describe "${SQL_INSTANCE_NAME}" >/dev/null 2>&1; then
  echo "Creating Cloud SQL instance: ${SQL_INSTANCE_NAME}"
  SQL_CREATE_CMD=(
    gcloud sql instances create "${SQL_INSTANCE_NAME}"
    --database-version "${SQL_DATABASE_VERSION}"
    --region "${REGION}"
    --storage-size "${SQL_STORAGE_SIZE_GB}"
    --storage-type SSD
    --availability-type zonal
    --network "projects/${PROJECT_ID}/global/networks/${ACTIVE_NETWORK}"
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
fi

apply_cloudsql_labels "${SQL_INSTANCE_NAME}" "${COMMON_LABELS}"

if ! gcloud sql databases describe "${SQL_DATABASE_NAME}" --instance "${SQL_INSTANCE_NAME}" >/dev/null 2>&1; then
  gcloud sql databases create "${SQL_DATABASE_NAME}" --instance "${SQL_INSTANCE_NAME}"
fi

SQL_DB_PASSWORD="$(gcloud secrets versions access latest --secret "${SQL_DB_PASSWORD_SECRET}")"

if gcloud sql users list --instance "${SQL_INSTANCE_NAME}" --format='value(name)' | grep -qx "${SQL_DATABASE_USER}"; then
  gcloud sql users set-password "${SQL_DATABASE_USER}" \
    --instance "${SQL_INSTANCE_NAME}" \
    --password "${SQL_DB_PASSWORD}"
else
  gcloud sql users create "${SQL_DATABASE_USER}" \
    --instance "${SQL_INSTANCE_NAME}" \
    --password "${SQL_DB_PASSWORD}"
fi

MEMORYSTORE_HOST="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(host)')"
MEMORYSTORE_PORT="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(port)')"
SQL_PRIVATE_IP="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(ipAddresses[0].ipAddress)')"

echo
echo "Bootstrap complete."
echo "Deployment bucket: gs://${DEPLOYMENT_BUCKET_NAME}"
echo "Runtime SA: ${RUNTIME_SA_EMAIL}"
echo "Runtime SA display name: ${RUNTIME_SA_DISPLAY_NAME}"
echo "Runtime SA description: ${RUNTIME_SA_DESCRIPTION}"
echo "Memorystore endpoint: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP: ${SQL_PRIVATE_IP}"
if is_true "${USE_CUSTOM_VPC}"; then
  echo "Cloud NAT: ${NAT_NAME} via router ${NAT_ROUTER_NAME}"
fi
