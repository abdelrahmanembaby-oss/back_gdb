#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  PROJECT_ID REGION ZONE DEPLOYMENT_BUCKET_NAME ARTIFACT_REPO RUNTIME_SA_NAME \
  DEPLOYER_SA_NAME APP_ENV_SECRET WORKER_ENV_SECRET WEB_BUILD_ENV_SECRET \
  FLOWER_BASIC_AUTH_SECRET VECTOR_API_KEYS_SECRET VECTOR_BUCKET_SECRET \
  RASTER_API_KEYS_SECRET RASTER_BUCKET_SECRET SQL_DB_PASSWORD_SECRET \
  GCS_SERVICE_ACCOUNT_JSON_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET \
  SQL_INSTANCE_NAME MEMORYSTORE_INSTANCE RUN_SERVICE_NAME WEB_SERVICE_NAME \
  FLOWER_SERVICE_NAME CELERY_LIGHT_WORKER_POOL_NAME \
  CELERY_BEAT_WORKER_POOL_NAME VECTOR_ORIGIN_SERVICE_NAME VECTOR_GATEWAY_SERVICE_NAME \
  RASTER_ORIGIN_SERVICE_NAME RASTER_GATEWAY_SERVICE_NAME WIF_POOL_ID WIF_PROVIDER_ID

set_project
set_runtime_service_account
set_deployer_service_account
set_runtime_service_account_metadata
set_deployer_service_account_metadata
set_common_labels "inventory"
set_edge_resource_names

echo "Environment resource inventory for ${ENVIRONMENT} in project ${PROJECT_ID}"
echo "Network mode: ${NETWORK_MODE}"
echo "Base labels: ${COMMON_LABELS}"
echo
printf '%-22s %-24s %-48s %s\n' "Scope" "Type" "Name" "Status"
printf '%-22s %-24s %-48s %s\n' "----------------------" "------------------------" "------------------------------------------------" "--------"

print_inventory_row "project" "deployment-bucket" "${DEPLOYMENT_BUCKET_NAME}" \
  "$(resource_status gcloud storage buckets describe "gs://${DEPLOYMENT_BUCKET_NAME}")"
print_inventory_row "project" "artifact-registry" "${ARTIFACT_REPO}" \
  "$(resource_status gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}")"
print_inventory_row "project" "memorystore" "${MEMORYSTORE_INSTANCE}" \
  "$(resource_status gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}")"
print_inventory_row "project" "cloudsql" "${SQL_INSTANCE_NAME}" \
  "$(resource_status gcloud sql instances describe "${SQL_INSTANCE_NAME}")"
print_inventory_row "project" "cloud-run-api" "${RUN_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${RUN_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "cloud-run-web" "${WEB_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${WEB_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "cloud-run-flower" "${FLOWER_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${FLOWER_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "worker-pool" "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "$(resource_status gcloud beta run worker-pools describe "${CELERY_LIGHT_WORKER_POOL_NAME}" --region "${REGION}")"
if is_true "${ENABLE_CELERY_HEAVY_POOL:-false}"; then
  print_inventory_row "project" "worker-pool" "${CELERY_HEAVY_WORKER_POOL_NAME}" \
    "$(resource_status gcloud beta run worker-pools describe "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}")"
elif [[ -n "${CELERY_HEAVY_WORKER_POOL_NAME:-}" ]]; then
  print_inventory_row "project" "worker-pool" "${CELERY_HEAVY_WORKER_POOL_NAME}" "disabled"
fi
print_inventory_row "project" "worker-pool" "${CELERY_BEAT_WORKER_POOL_NAME}" \
  "$(resource_status gcloud beta run worker-pools describe "${CELERY_BEAT_WORKER_POOL_NAME}" --region "${REGION}")"
print_inventory_row "project" "vector-origin" "${VECTOR_ORIGIN_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${VECTOR_ORIGIN_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "vector-gateway" "${VECTOR_GATEWAY_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${VECTOR_GATEWAY_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "raster-origin" "${RASTER_ORIGIN_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${RASTER_ORIGIN_SERVICE_NAME}" --region "${REGION}")"
print_inventory_row "project" "raster-gateway" "${RASTER_GATEWAY_SERVICE_NAME}" \
  "$(resource_status gcloud run services describe "${RASTER_GATEWAY_SERVICE_NAME}" --region "${REGION}")"

for secret_name in \
  "${APP_ENV_SECRET}" \
  "${WORKER_ENV_SECRET}" \
  "${WEB_BUILD_ENV_SECRET}" \
  "${FLOWER_BASIC_AUTH_SECRET}" \
  "${GCS_SERVICE_ACCOUNT_JSON_SECRET}" \
  "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}" \
  "${VECTOR_API_KEYS_SECRET}" \
  "${VECTOR_BUCKET_SECRET}" \
  "${RASTER_API_KEYS_SECRET}" \
  "${RASTER_BUCKET_SECRET}" \
  "${SQL_DB_PASSWORD_SECRET}"; do
  print_inventory_row "secret" "secret-manager" "${secret_name}" \
    "$(resource_status gcloud secrets describe "${secret_name}")"
done

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  for secret_name in \
    "${PROMETHEUS_METRICS_TOKEN_SECRET}" \
    "${PROMETHEUS_API_CONFIG_SECRET}" \
    "${PROMETHEUS_FLOWER_CONFIG_SECRET}" \
    "${GRAFANA_ADMIN_PASSWORD_SECRET}"; do
    print_inventory_row "secret" "secret-manager" "${secret_name}" \
      "$(resource_status gcloud secrets describe "${secret_name}")"
  done
fi

for sa_email in \
  "${RUNTIME_SA_EMAIL}" \
  "${DEPLOYER_SA_EMAIL}"; do
  print_inventory_row "iam" "service-account" "${sa_email}" \
    "$(resource_status gcloud iam service-accounts describe "${sa_email}")"
done

print_inventory_row "iam" "wif-pool" "${WIF_POOL_ID}" \
  "$(resource_status gcloud iam workload-identity-pools describe "${WIF_POOL_ID}" --location global)"
print_inventory_row "iam" "wif-provider" "${WIF_PROVIDER_ID}" \
  "$(resource_status gcloud iam workload-identity-pools providers describe "${WIF_PROVIDER_ID}" --location global --workload-identity-pool "${WIF_POOL_ID}")"

print_inventory_row "network" "vpc" "${ACTIVE_NETWORK}" \
  "$(resource_status gcloud compute networks describe "${ACTIVE_NETWORK}")"
if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
  print_inventory_row "network" "subnet" "${ACTIVE_SUBNET}" \
    "$(resource_status gcloud compute networks subnets describe "${ACTIVE_SUBNET}" --region "${REGION}")"
fi

if should_manage_nat_gateway; then
  print_inventory_row "network" "cloud-router" "${NAT_ROUTER_NAME}" \
    "$(resource_status gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}")"
  print_inventory_row "network" "cloud-nat" "${NAT_NAME}" \
    "$(resource_status gcloud compute routers nats describe "${NAT_NAME}" --router "${NAT_ROUTER_NAME}" --region "${REGION}")"
fi

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  print_inventory_row "monitoring" "vm" "${OBSERVABILITY_VM_NAME}" \
    "$(resource_status gcloud compute instances describe "${OBSERVABILITY_VM_NAME}" --zone "${ZONE}")"
  print_inventory_row "monitoring" "firewall-rule" "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh" \
    "$(resource_status gcloud compute firewall-rules describe "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh")"
fi

if is_true "${GLOBAL_EDGE_ENABLED:-false}"; then
  print_inventory_row "edge" "global-ip" "${WEB_EDGE_IP_NAME}" \
    "$(resource_status gcloud compute addresses describe "${WEB_EDGE_IP_NAME}" --global)"
  print_inventory_row "edge" "ssl-cert" "${WEB_EDGE_CERT_NAME}" \
    "$(resource_status gcloud compute ssl-certificates describe "${WEB_EDGE_CERT_NAME}" --global)"
  print_inventory_row "edge" "serverless-neg" "${WEB_EDGE_NEG_NAME}" \
    "$(resource_status gcloud compute network-endpoint-groups describe "${WEB_EDGE_NEG_NAME}" --region "${REGION}")"
  print_inventory_row "edge" "backend-service" "${WEB_EDGE_BACKEND_NAME}" \
    "$(resource_status gcloud compute backend-services describe "${WEB_EDGE_BACKEND_NAME}" --global)"
  print_inventory_row "edge" "url-map" "${WEB_EDGE_URL_MAP_NAME}" \
    "$(resource_status gcloud compute url-maps describe "${WEB_EDGE_URL_MAP_NAME}" --global)"
  print_inventory_row "edge" "https-proxy" "${WEB_EDGE_HTTPS_PROXY_NAME}" \
    "$(resource_status gcloud compute target-https-proxies describe "${WEB_EDGE_HTTPS_PROXY_NAME}" --global)"
  print_inventory_row "edge" "https-rule" "${WEB_EDGE_HTTPS_RULE_NAME}" \
    "$(resource_status gcloud compute forwarding-rules describe "${WEB_EDGE_HTTPS_RULE_NAME}" --global)"

  print_inventory_row "edge" "global-ip" "${API_EDGE_IP_NAME}" \
    "$(resource_status gcloud compute addresses describe "${API_EDGE_IP_NAME}" --global)"
  print_inventory_row "edge" "ssl-cert" "${API_EDGE_CERT_NAME}" \
    "$(resource_status gcloud compute ssl-certificates describe "${API_EDGE_CERT_NAME}" --global)"
  print_inventory_row "edge" "serverless-neg" "${API_EDGE_NEG_NAME}" \
    "$(resource_status gcloud compute network-endpoint-groups describe "${API_EDGE_NEG_NAME}" --region "${REGION}")"
  print_inventory_row "edge" "backend-service" "${API_EDGE_BACKEND_NAME}" \
    "$(resource_status gcloud compute backend-services describe "${API_EDGE_BACKEND_NAME}" --global)"
  print_inventory_row "edge" "url-map" "${API_EDGE_URL_MAP_NAME}" \
    "$(resource_status gcloud compute url-maps describe "${API_EDGE_URL_MAP_NAME}" --global)"
  print_inventory_row "edge" "https-proxy" "${API_EDGE_HTTPS_PROXY_NAME}" \
    "$(resource_status gcloud compute target-https-proxies describe "${API_EDGE_HTTPS_PROXY_NAME}" --global)"
  print_inventory_row "edge" "https-rule" "${API_EDGE_HTTPS_RULE_NAME}" \
    "$(resource_status gcloud compute forwarding-rules describe "${API_EDGE_HTTPS_RULE_NAME}" --global)"
fi
