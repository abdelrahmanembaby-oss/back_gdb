#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"
EXECUTE_FLAG="${2:-}"

load_config "${CONFIG_FILE}"
resolve_network_settings

peering_exists() {
  gcloud services vpc-peerings list \
    --network "${ACTIVE_NETWORK}" \
    --service servicenetworking.googleapis.com \
    --format='value(peering)' | grep -q .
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

if [[ "${EXECUTE_FLAG}" != "--execute" ]]; then
  echo "This script deletes the ${ENVIRONMENT} deployment resources created by deploy/scripts/gcp."
  echo "No changes were made."
  echo
  echo "Review the inventory first:"
  echo "  bash deploy/scripts/gcp/09_inventory_environment_resources.sh ${CONFIG_FILE}"
  echo
  echo "Run the cleanup when ready:"
  echo "  bash deploy/scripts/gcp/10_cleanup_environment_resources.sh ${CONFIG_FILE} --execute"
  exit 0
fi

set_project
set_runtime_service_account
set_deployer_service_account
set_edge_resource_names

for service_name in \
  "${WEB_SERVICE_NAME}" \
  "${RUN_SERVICE_NAME}" \
  "${FLOWER_SERVICE_NAME}" \
  "${VECTOR_GATEWAY_SERVICE_NAME}" \
  "${VECTOR_ORIGIN_SERVICE_NAME}" \
  "${RASTER_GATEWAY_SERVICE_NAME}" \
  "${RASTER_ORIGIN_SERVICE_NAME}"; do
  if delete_if_exists "Cloud Run service ${service_name}" \
    gcloud run services describe "${service_name}" --region "${REGION}"; then
    gcloud run services delete "${service_name}" --region "${REGION}" --quiet
  fi
done

for worker_pool_name in \
  "${CELERY_LIGHT_WORKER_POOL_NAME}" \
  "${CELERY_BEAT_WORKER_POOL_NAME}"; do
  if delete_if_exists "worker pool ${worker_pool_name}" \
    gcloud beta run worker-pools describe "${worker_pool_name}" --region "${REGION}"; then
    gcloud beta run worker-pools delete "${worker_pool_name}" --region "${REGION}" --quiet
  fi
done

if is_true "${ENABLE_CELERY_HEAVY_POOL:-false}"; then
  if delete_if_exists "worker pool ${CELERY_HEAVY_WORKER_POOL_NAME}" \
    gcloud beta run worker-pools describe "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}"; then
    gcloud beta run worker-pools delete "${CELERY_HEAVY_WORKER_POOL_NAME}" --region "${REGION}" --quiet
  fi
fi

if delete_if_exists "worker VM ${WORKER_VM_NAME}" \
  gcloud compute instances describe "${WORKER_VM_NAME}" --zone "${ZONE}"; then
  gcloud compute instances delete "${WORKER_VM_NAME}" --zone "${ZONE}" --quiet
fi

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

if delete_if_exists "Artifact Registry repo ${ARTIFACT_REPO}" \
  gcloud artifacts repositories describe "${ARTIFACT_REPO}" --location "${REGION}"; then
  gcloud artifacts repositories delete "${ARTIFACT_REPO}" --location "${REGION}" --quiet
fi

for sa_email in \
  "${DEPLOYER_SA_EMAIL}" \
  "${RUNTIME_SA_EMAIL}"; do
  if delete_if_exists "service account ${sa_email}" \
    gcloud iam service-accounts describe "${sa_email}"; then
    gcloud iam service-accounts delete "${sa_email}" --quiet
  fi
done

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
  if delete_if_exists "Secret Manager secret ${secret_name}" \
    gcloud secrets describe "${secret_name}"; then
    gcloud secrets delete "${secret_name}" --quiet
  fi
done

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  if delete_if_exists "observability VM ${OBSERVABILITY_VM_NAME}" \
    gcloud compute instances describe "${OBSERVABILITY_VM_NAME}" --zone "${ZONE}"; then
    gcloud compute instances delete "${OBSERVABILITY_VM_NAME}" --zone "${ZONE}" --quiet
  fi

  for secret_name in \
    "${PROMETHEUS_METRICS_TOKEN_SECRET}" \
    "${PROMETHEUS_API_CONFIG_SECRET}" \
    "${PROMETHEUS_FLOWER_CONFIG_SECRET}" \
    "${GRAFANA_ADMIN_PASSWORD_SECRET}"; do
    if delete_if_exists "Secret Manager secret ${secret_name}" \
      gcloud secrets describe "${secret_name}"; then
      gcloud secrets delete "${secret_name}" --quiet
    fi
  done

  if delete_if_exists "observability SSH firewall rule ${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh" \
    gcloud compute firewall-rules describe "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh"; then
    gcloud compute firewall-rules delete "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh" --quiet
  fi
fi

if is_true "${GLOBAL_EDGE_ENABLED:-false}"; then
  for rule_name in \
    "${WEB_EDGE_HTTPS_RULE_NAME}" \
    "${API_EDGE_HTTPS_RULE_NAME}"; do
    if delete_if_exists "global forwarding rule ${rule_name}" \
      gcloud compute forwarding-rules describe "${rule_name}" --global; then
      gcloud compute forwarding-rules delete "${rule_name}" --global --quiet
    fi
  done

  for proxy_name in \
    "${WEB_EDGE_HTTPS_PROXY_NAME}" \
    "${API_EDGE_HTTPS_PROXY_NAME}"; do
    if delete_if_exists "target HTTPS proxy ${proxy_name}" \
      gcloud compute target-https-proxies describe "${proxy_name}" --global; then
      gcloud compute target-https-proxies delete "${proxy_name}" --global --quiet
    fi
  done

  for url_map_name in \
    "${WEB_EDGE_URL_MAP_NAME}" \
    "${API_EDGE_URL_MAP_NAME}"; do
    if delete_if_exists "URL map ${url_map_name}" \
      gcloud compute url-maps describe "${url_map_name}" --global; then
      gcloud compute url-maps delete "${url_map_name}" --global --quiet
    fi
  done

  for backend_name in \
    "${WEB_EDGE_BACKEND_NAME}" \
    "${API_EDGE_BACKEND_NAME}"; do
    if delete_if_exists "backend service ${backend_name}" \
      gcloud compute backend-services describe "${backend_name}" --global; then
      gcloud compute backend-services delete "${backend_name}" --global --quiet
    fi
  done

  for neg_name in \
    "${WEB_EDGE_NEG_NAME}" \
    "${API_EDGE_NEG_NAME}"; do
    if delete_if_exists "serverless NEG ${neg_name}" \
      gcloud compute network-endpoint-groups describe "${neg_name}" --region "${REGION}"; then
      gcloud compute network-endpoint-groups delete "${neg_name}" --region "${REGION}" --quiet
    fi
  done

  for cert_name in \
    "${WEB_EDGE_CERT_NAME}" \
    "${API_EDGE_CERT_NAME}"; do
    if delete_if_exists "managed certificate ${cert_name}" \
      gcloud compute ssl-certificates describe "${cert_name}" --global; then
      gcloud compute ssl-certificates delete "${cert_name}" --global --quiet
    fi
  done

  for ip_name in \
    "${WEB_EDGE_IP_NAME}" \
    "${API_EDGE_IP_NAME}"; do
    if delete_if_exists "global IP ${ip_name}" \
      gcloud compute addresses describe "${ip_name}" --global; then
      gcloud compute addresses delete "${ip_name}" --global --quiet
    fi
  done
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

if should_manage_nat_gateway; then
  if delete_if_exists "Cloud NAT ${NAT_NAME}" \
    gcloud compute routers nats describe "${NAT_NAME}" --router "${NAT_ROUTER_NAME}" --region "${REGION}"; then
    gcloud compute routers nats delete "${NAT_NAME}" --router "${NAT_ROUTER_NAME}" --region "${REGION}" --quiet
  fi

  if delete_if_exists "Cloud Router ${NAT_ROUTER_NAME}" \
    gcloud compute routers describe "${NAT_ROUTER_NAME}" --region "${REGION}"; then
    gcloud compute routers delete "${NAT_ROUTER_NAME}" --region "${REGION}" --quiet
  fi
fi

if delete_if_exists "worker SSH firewall rule ${WORKER_NETWORK_TAG}-allow-iap-ssh" \
  gcloud compute firewall-rules describe "${WORKER_NETWORK_TAG}-allow-iap-ssh"; then
  gcloud compute firewall-rules delete "${WORKER_NETWORK_TAG}-allow-iap-ssh" --quiet
fi

if is_true "${USE_CUSTOM_VPC}"; then
  if delete_if_exists "service networking peering for ${ACTIVE_NETWORK}" peering_exists; then
    gcloud services vpc-peerings delete \
      --service servicenetworking.googleapis.com \
      --network "${ACTIVE_NETWORK}" \
      --quiet
  fi

  if delete_if_exists "private service range ${SQL_PRIVATE_RANGE_NAME}" \
    gcloud compute addresses describe "${SQL_PRIVATE_RANGE_NAME}" --global; then
    gcloud compute addresses delete "${SQL_PRIVATE_RANGE_NAME}" --global --quiet
  fi

  if delete_if_exists "subnet ${ACTIVE_SUBNET}" \
    gcloud compute networks subnets describe "${ACTIVE_SUBNET}" --region "${REGION}"; then
    gcloud compute networks subnets delete "${ACTIVE_SUBNET}" --region "${REGION}" --quiet
  fi

  if delete_if_exists "VPC network ${ACTIVE_NETWORK}" \
    gcloud compute networks describe "${ACTIVE_NETWORK}"; then
    gcloud compute networks delete "${ACTIVE_NETWORK}" --quiet
  fi
fi

echo
echo "Cleanup complete for ${ENVIRONMENT}."
echo "Bucket gs://${DEPLOYMENT_BUCKET_NAME} was left in place so data is not removed by accident."
