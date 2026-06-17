#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"

if ! is_true "${GLOBAL_EDGE_ENABLED:-false}"; then
  echo "Global edge is disabled for ${ENVIRONMENT}. Skipping load balancer and CDN setup."
  exit 0
fi

require_vars \
  PROJECT_ID REGION RUN_SERVICE_NAME WEB_SERVICE_NAME WEB_EDGE_DOMAIN API_EDGE_DOMAIN

set_project
set_edge_resource_names

ensure_global_ip() {
  local name="$1"

  if ! gcloud compute addresses describe "${name}" --global >/dev/null 2>&1; then
    gcloud compute addresses create "${name}" --global --network-tier=PREMIUM
  fi
}

ensure_managed_cert() {
  local name="$1"
  local domain="$2"

  if ! gcloud compute ssl-certificates describe "${name}" --global >/dev/null 2>&1; then
    gcloud compute ssl-certificates create "${name}" \
      --domains "${domain}" \
      --global
  fi
}

ensure_serverless_neg() {
  local name="$1"
  local service_name="$2"

  if ! gcloud compute network-endpoint-groups describe "${name}" --region "${REGION}" >/dev/null 2>&1; then
    gcloud compute network-endpoint-groups create "${name}" \
      --region "${REGION}" \
      --network-endpoint-type serverless \
      --cloud-run-service "${service_name}"
  fi
}

ensure_backend_service() {
  local backend_name="$1"
  local neg_name="$2"
  local enable_cdn="$3"
  local cache_mode="$4"
  local neg_ref

  neg_ref="https://www.googleapis.com/compute/v1/projects/${PROJECT_ID}/regions/${REGION}/networkEndpointGroups/${neg_name}"

  if ! gcloud compute backend-services describe "${backend_name}" --global >/dev/null 2>&1; then
    gcloud compute backend-services create "${backend_name}" \
      --global \
      --load-balancing-scheme=EXTERNAL_MANAGED \
      --protocol=HTTP
  fi

  if ! gcloud compute backend-services describe "${backend_name}" --global --format='value(backends[].group)' | grep -qx "${neg_ref}"; then
    gcloud compute backend-services add-backend "${backend_name}" \
      --global \
      --network-endpoint-group "${neg_name}" \
      --network-endpoint-group-region "${REGION}"
  fi

  if is_true "${enable_cdn}"; then
    gcloud compute backend-services update "${backend_name}" \
      --global \
      --enable-cdn \
      --cache-mode "${cache_mode}" >/dev/null
  fi
}

ensure_url_map() {
  local url_map_name="$1"
  local backend_name="$2"

  if ! gcloud compute url-maps describe "${url_map_name}" --global >/dev/null 2>&1; then
    gcloud compute url-maps create "${url_map_name}" \
      --default-service "${backend_name}"
  else
    gcloud compute url-maps set-default-service "${url_map_name}" \
      --default-service "${backend_name}" \
      --global >/dev/null
  fi
}

ensure_https_proxy() {
  local proxy_name="$1"
  local cert_name="$2"
  local url_map_name="$3"

  if ! gcloud compute target-https-proxies describe "${proxy_name}" --global >/dev/null 2>&1; then
    gcloud compute target-https-proxies create "${proxy_name}" \
      --global \
      --ssl-certificates "${cert_name}" \
      --url-map "${url_map_name}" \
      --http-keep-alive-timeout-sec "${EDGE_HTTP_KEEP_ALIVE_TIMEOUT_SEC:-610}"
  else
    gcloud compute target-https-proxies update "${proxy_name}" \
      --global \
      --ssl-certificates "${cert_name}" \
      --url-map "${url_map_name}" \
      --http-keep-alive-timeout-sec "${EDGE_HTTP_KEEP_ALIVE_TIMEOUT_SEC:-610}" >/dev/null
  fi
}

ensure_https_rule() {
  local rule_name="$1"
  local ip_name="$2"
  local proxy_name="$3"

  if ! gcloud compute forwarding-rules describe "${rule_name}" --global >/dev/null 2>&1; then
    gcloud compute forwarding-rules create "${rule_name}" \
      --global \
      --load-balancing-scheme=EXTERNAL_MANAGED \
      --network-tier=PREMIUM \
      --address "${ip_name}" \
      --target-https-proxy "${proxy_name}" \
      --ports 443
  fi
}

deploy_edge_stack() {
  local stack_name="$1"
  local domain="$2"
  local service_name="$3"
  local ip_name="$4"
  local cert_name="$5"
  local neg_name="$6"
  local backend_name="$7"
  local url_map_name="$8"
  local proxy_name="$9"
  local rule_name="${10}"
  local enable_cdn="${11}"
  local cache_mode="${12}"
  local ip_address

  echo "Configuring ${stack_name} edge for domain ${domain}"
  ensure_global_ip "${ip_name}"
  ensure_managed_cert "${cert_name}" "${domain}"
  ensure_serverless_neg "${neg_name}" "${service_name}"
  ensure_backend_service "${backend_name}" "${neg_name}" "${enable_cdn}" "${cache_mode}"
  ensure_url_map "${url_map_name}" "${backend_name}"
  ensure_https_proxy "${proxy_name}" "${cert_name}" "${url_map_name}"
  ensure_https_rule "${rule_name}" "${ip_name}" "${proxy_name}"

  ip_address="$(gcloud compute addresses describe "${ip_name}" --global --format='value(address)')"
  echo "${stack_name} edge IP: ${ip_address}"
  echo "Create/confirm a DNS A record for ${domain} -> ${ip_address}"
  echo "Managed certificate status:"
  gcloud compute ssl-certificates describe "${cert_name}" --global --format='yaml(name,managed.status,managed.domainStatus)'
}

deploy_edge_stack \
  "web" \
  "${WEB_EDGE_DOMAIN}" \
  "${WEB_SERVICE_NAME}" \
  "${WEB_EDGE_IP_NAME}" \
  "${WEB_EDGE_CERT_NAME}" \
  "${WEB_EDGE_NEG_NAME}" \
  "${WEB_EDGE_BACKEND_NAME}" \
  "${WEB_EDGE_URL_MAP_NAME}" \
  "${WEB_EDGE_HTTPS_PROXY_NAME}" \
  "${WEB_EDGE_HTTPS_RULE_NAME}" \
  "${WEB_EDGE_ENABLE_CDN:-true}" \
  "${WEB_EDGE_CDN_CACHE_MODE:-USE_ORIGIN_HEADERS}"

deploy_edge_stack \
  "api" \
  "${API_EDGE_DOMAIN}" \
  "${RUN_SERVICE_NAME}" \
  "${API_EDGE_IP_NAME}" \
  "${API_EDGE_CERT_NAME}" \
  "${API_EDGE_NEG_NAME}" \
  "${API_EDGE_BACKEND_NAME}" \
  "${API_EDGE_URL_MAP_NAME}" \
  "${API_EDGE_HTTPS_PROXY_NAME}" \
  "${API_EDGE_HTTPS_RULE_NAME}" \
  "${API_EDGE_ENABLE_CDN:-false}" \
  "${API_EDGE_CDN_CACHE_MODE:-USE_ORIGIN_HEADERS}"

echo "Global edge deployment complete."
