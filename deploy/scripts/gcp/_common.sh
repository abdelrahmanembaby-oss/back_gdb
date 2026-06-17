#!/usr/bin/env bash

resolve_config_input() {
  local candidate="${1:-}"
  local script_dir
  local env_root
  local env_name

  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  env_root="$(cd "${script_dir}/../../env" && pwd)"

  if [[ -z "${candidate}" ]]; then
    echo "${script_dir}/config.env.example"
    return 0
  fi

  if [[ -f "${candidate}" ]]; then
    echo "$(cd "$(dirname "${candidate}")" && pwd)/$(basename "${candidate}")"
    return 0
  fi

  if [[ -d "${candidate}" && -f "${candidate}/config.env" ]]; then
    echo "$(cd "${candidate}" && pwd)/config.env"
    return 0
  fi

  env_name="$(printf '%s' "${candidate}" | tr '[:upper:]' '[:lower:]')"
  if [[ -f "${env_root}/${env_name}/config.env" ]]; then
    echo "${env_root}/${env_name}/config.env"
    return 0
  fi

  echo "${candidate}"
}

load_config() {
  local config_file
  local resolved_file

  config_file="$(resolve_config_input "${1:-}")"

  if [[ -z "${config_file}" || ! -f "${config_file}" ]]; then
    echo "Config file not found: ${1:-}"
    echo "Use a config path, an environment directory, or an environment name such as prod or preprod."
    exit 1
  fi

  CONFIG_FILE="${config_file}"
  CONFIG_DIR="$(cd "$(dirname "${CONFIG_FILE}")" && pwd)"

  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"

  validate_environment_contract

  for resolved_file in \
    "$(resolve_config_path "${PROMETHEUS_ENV_FILE:-}")" \
    "$(resolve_config_path "${GRAFANA_ENV_FILE:-}")" \
    "$(resolve_config_path "${VECTOR_TILE_ENV_FILE:-}")" \
    "$(resolve_config_path "${RASTER_TILE_ENV_FILE:-}")"; do
    if [[ -n "${resolved_file}" ]]; then
      if [[ ! -f "${resolved_file}" ]]; then
        echo "Referenced env file not found: ${resolved_file}"
        exit 1
      fi
      # shellcheck disable=SC1090
      source "${resolved_file}"
    fi
  done

  BUILD_STATE_FILE="$(resolve_config_path "${BUILD_STATE_FILE:-.last_build.env}")"
  if [[ -f "${BUILD_STATE_FILE}" ]]; then
    # shellcheck disable=SC1090
    source "${BUILD_STATE_FILE}"
  fi
}

config_file_is_example() {
  [[ "$(basename "${CONFIG_FILE:-}")" == "config.env.example" ]]
}

validate_environment_contract() {
  local expected_project_id="${EXPECTED_PROJECT_ID:-}"

  if config_file_is_example; then
    return 0
  fi

  if [[ -n "${expected_project_id}" && "${PROJECT_ID:-}" != "${expected_project_id}" ]]; then
    echo "Config mismatch for ${ENVIRONMENT:-unknown}: expected PROJECT_ID=${expected_project_id}, found ${PROJECT_ID:-unset}."
    exit 1
  fi

  if is_true "${REQUIRE_CUSTOM_VPC:-false}"; then
    if ! is_true "${USE_CUSTOM_VPC:-false}"; then
      echo "Config mismatch for ${ENVIRONMENT:-unknown}: REQUIRE_CUSTOM_VPC=true but USE_CUSTOM_VPC is not enabled."
      exit 1
    fi

    require_vars NETWORK SUBNET
  fi

  if is_true "${REQUIRE_DEDICATED_PRIVATE_VPC:-false}"; then
    require_vars NETWORK SUBNET

    if [[ "${NETWORK}" == "${DEFAULT_VPC_NETWORK:-default}" ]]; then
      echo "Config mismatch for ${ENVIRONMENT:-unknown}: a dedicated private VPC is required, but NETWORK points at the default VPC."
      exit 1
    fi

    if [[ -n "${DEFAULT_VPC_SUBNET:-}" && "${SUBNET}" == "${DEFAULT_VPC_SUBNET}" ]]; then
      echo "Config mismatch for ${ENVIRONMENT:-unknown}: a dedicated private VPC is required, but SUBNET matches the default subnet."
      exit 1
    fi
  fi
}

require_vars() {
  local missing=0
  local var

  for var in "$@"; do
    if [[ -z "${!var:-}" ]]; then
      echo "Missing required config value: ${var}"
      missing=1
    fi
  done

  if [[ "${missing}" -ne 0 ]]; then
    exit 1
  fi
}

to_lower() {
  printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]'
}

sanitize_label_value() {
  local value

  value="$(to_lower "${1:-}")"
  value="$(printf '%s' "${value}" | sed -E 's/[^a-z0-9_-]+/-/g; s/^-+//; s/-+$//; s/--+/-/g')"

  if [[ -z "${value}" ]]; then
    value="na"
  fi

  printf '%.63s' "${value}"
}

is_true() {
  case "$(to_lower "${1:-false}")" in
    1|true|t|yes|y|on)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

resolve_config_path() {
  local candidate="${1:-}"

  if [[ -z "${candidate}" ]]; then
    echo ""
    return 0
  fi

  if [[ "${candidate}" = /* ]]; then
    echo "${candidate}"
  else
    echo "${CONFIG_DIR}/${candidate}"
  fi
}

set_project() {
  gcloud config set project "${PROJECT_ID}" >/dev/null
}

set_runtime_service_account() {
  RUNTIME_SA_EMAIL="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
}

set_deployer_service_account() {
  DEPLOYER_SA_EMAIL="${DEPLOYER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
}

title_case() {
  local value="${1:-}"
  value="${value//-/ }"
  value="${value//_/ }"
  printf '%s' "${value}" | awk '{for (i=1; i<=NF; ++i) {$i=toupper(substr($i,1,1)) tolower(substr($i,2))} print}'
}

set_runtime_service_account_metadata() {
  local env_title app_title
  env_title="$(title_case "${ENVIRONMENT:-prod}")"
  app_title="$(title_case "${APP_NAME:-griidai}")"
  RUNTIME_SA_DISPLAY_NAME="${app_title} ${env_title} Runtime Service Account"
  RUNTIME_SA_DESCRIPTION="Shared runtime identity for ${app_title} ${env_title}: API, frontend, workers, Flower, vector tiles, and raster tiles."
}

set_deployer_service_account_metadata() {
  local env_title app_title
  env_title="$(title_case "${ENVIRONMENT:-prod}")"
  app_title="$(title_case "${APP_NAME:-griidai}")"
  DEPLOYER_SA_DISPLAY_NAME="${app_title} ${env_title} GitHub Deployer Service Account"
  DEPLOYER_SA_DESCRIPTION="CI/CD deployer identity for ${app_title} ${env_title}, separated from runtime access."
}

set_image_refs() {
  DEPLOY_IMAGE_TAG="${DEPLOY_IMAGE_TAG:-${IMAGE_TAG}}"
  API_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/fastapi:${DEPLOY_IMAGE_TAG}"
  CELERY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/celery:${DEPLOY_IMAGE_TAG}"
  FLOWER_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/flower:${DEPLOY_IMAGE_TAG}"
  WEB_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/frontend:${DEPLOY_IMAGE_TAG}"
  VECTOR_GATEWAY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/vectortiles-gateway:${DEPLOY_IMAGE_TAG}"
  RASTER_ORIGIN_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/rastertiles-origin:${DEPLOY_IMAGE_TAG}"
  RASTER_GATEWAY_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/rastertiles-gateway:${DEPLOY_IMAGE_TAG}"
}

persist_build_state() {
  local state_file="${BUILD_STATE_FILE}"
  local var

  mkdir -p "$(dirname "${state_file}")"
  : > "${state_file}"

  for var in \
    DEPLOY_IMAGE_TAG BUILD_CREATED_AT_UTC BACKEND_SOURCE_SHA FRONTEND_SOURCE_SHA \
    LAST_BUILD_TARGET BUILT_COMPONENTS API_IMAGE CELERY_IMAGE FLOWER_IMAGE WEB_IMAGE \
    VECTOR_GATEWAY_IMAGE RASTER_ORIGIN_IMAGE RASTER_GATEWAY_IMAGE; do
    if [[ -n "${!var+x}" ]]; then
      printf '%s=%q\n' "${var}" "${!var}" >> "${state_file}"
    fi
  done
}

build_state_has_component() {
  local wanted="${1:-}"
  local haystack=",${BUILT_COMPONENTS:-},"

  [[ "${haystack}" == *",${wanted},"* ]]
}

print_build_state_summary() {
  local component_key="${1:-}"
  local component_label="${2:-${component_key}}"

  echo "Build state file: ${BUILD_STATE_FILE}"
  echo "Configured image tag: ${IMAGE_TAG}"
  echo "Deploy image tag in use: ${DEPLOY_IMAGE_TAG:-${IMAGE_TAG}}"

  if [[ -n "${BUILD_CREATED_AT_UTC:-}" ]]; then
    echo "Recorded build timestamp (UTC): ${BUILD_CREATED_AT_UTC}"
  else
    echo "Recorded build timestamp (UTC): unavailable"
  fi

  if [[ -n "${BACKEND_SOURCE_SHA:-}" ]]; then
    echo "Recorded backend commit: ${BACKEND_SOURCE_SHA}"
  fi

  if [[ -n "${FRONTEND_SOURCE_SHA:-}" ]]; then
    echo "Recorded frontend commit: ${FRONTEND_SOURCE_SHA}"
  fi

  if [[ -n "${BUILT_COMPONENTS:-}" ]]; then
    echo "Recorded build components: ${BUILT_COMPONENTS}"
  else
    echo "Recorded build components: none"
  fi

  if [[ -n "${component_key}" ]]; then
    if build_state_has_component "${component_key}"; then
      echo "Build coverage check: ${component_label} was included in the last recorded build."
    else
      echo "Warning: ${component_label} was not included in the last recorded build. Deploying now may keep serving an older image."
    fi
  fi
}

resolve_artifact_digest() {
  local image_ref="${1:-}"

  if [[ -z "${image_ref}" ]]; then
    echo ""
    return 0
  fi

  gcloud artifacts docker images describe "${image_ref}" \
    --format='value(image_summary.digest)' 2>/dev/null || true
}

log_expected_image_ref() {
  local label="${1}"
  local image_ref="${2}"
  local digest=""

  echo "${label} expected image tag: ${image_ref}"

  digest="$(resolve_artifact_digest "${image_ref}")"
  if [[ -n "${digest}" ]]; then
    echo "${label} expected image digest: ${digest}"
    echo "${label} expected deploy reference: ${image_ref%:*}@${digest}"
  else
    echo "Warning: could not resolve an Artifact Registry digest for ${label}. The tag will still be deployed, but digest verification is unavailable."
  fi
}

expected_image_matches_actual() {
  local expected_image="${1:-}"
  local actual_image="${2:-}"
  local digest=""

  if [[ -z "${expected_image}" || -z "${actual_image}" ]]; then
    return 1
  fi

  if [[ "${actual_image}" == "${expected_image}" ]]; then
    return 0
  fi

  digest="$(resolve_artifact_digest "${expected_image}")"
  if [[ -n "${digest}" && "${actual_image}" == *"@${digest}" ]]; then
    return 0
  fi

  return 1
}

expected_image_matches_any() {
  local expected_image="${1:-}"
  shift || true
  local candidate

  for candidate in "$@"; do
    if expected_image_matches_actual "${expected_image}" "${candidate}"; then
      return 0
    fi
  done

  return 1
}

log_cloud_run_service_release() {
  local label="${1}"
  local service_name="${2}"
  local region="${3}"
  local expected_image="${4:-}"
  local service_url=""
  local latest_revision=""
  local service_image=""
  local revision_image=""

  service_url="$(gcloud run services describe "${service_name}" --region "${region}" --format='value(status.url)' 2>/dev/null || true)"
  latest_revision="$(gcloud run services describe "${service_name}" --region "${region}" --format='value(status.latestReadyRevisionName)' 2>/dev/null || true)"
  service_image="$(gcloud run services describe "${service_name}" --region "${region}" --format='value(spec.template.spec.containers[0].image)' 2>/dev/null || true)"

  if [[ -n "${latest_revision}" ]]; then
    revision_image="$(gcloud run revisions describe "${latest_revision}" --region "${region}" --format='value(spec.containers[0].image)' 2>/dev/null || true)"
  fi

  echo "${label} service URL: ${service_url:-unavailable}"
  echo "${label} latest ready revision: ${latest_revision:-unavailable}"
  echo "${label} service template image: ${service_image:-unavailable}"

  if [[ -n "${revision_image}" ]]; then
    echo "${label} latest ready revision image: ${revision_image}"
  fi

  if [[ -n "${expected_image}" ]]; then
    if expected_image_matches_any "${expected_image}" "${revision_image}" "${service_image}"; then
      echo "${label} deployed image check: MATCH"
    else
      echo "${label} deployed image check: MISMATCH or unverifiable"
    fi
  fi

  echo "${label} inspect command: gcloud run revisions describe ${latest_revision:-<revision>} --region ${region} --format='yaml(spec.containers,status.conditions)'"
}

log_worker_pool_release() {
  local label="${1}"
  local pool_name="${2}"
  local region="${3}"
  local expected_image="${4:-}"
  local pool_image=""
  local generation=""
  local observed_generation=""

  pool_image="$(gcloud beta run worker-pools describe "${pool_name}" --region "${region}" --format='value(spec.template.spec.containers[0].image)' 2>/dev/null || true)"
  generation="$(gcloud beta run worker-pools describe "${pool_name}" --region "${region}" --format='value(metadata.generation)' 2>/dev/null || true)"
  observed_generation="$(gcloud beta run worker-pools describe "${pool_name}" --region "${region}" --format='value(status.observedGeneration)' 2>/dev/null || true)"

  echo "${label} worker pool image: ${pool_image:-unavailable}"
  echo "${label} worker pool generation: ${generation:-unavailable}"
  echo "${label} worker pool observed generation: ${observed_generation:-unavailable}"

  if [[ -n "${expected_image}" ]]; then
    if expected_image_matches_actual "${expected_image}" "${pool_image}"; then
      echo "${label} deployed image check: MATCH"
    else
      echo "${label} deployed image check: MISMATCH or unverifiable"
    fi
  fi

  echo "${label} inspect command: gcloud beta run worker-pools describe ${pool_name} --region ${region} --format='yaml(spec.template.containers,status,metadata.generation)'"
}

set_edge_resource_names() {
  local prefix

  prefix="${RESOURCE_PREFIX:-${APP_NAME}-${ENVIRONMENT}}"

  WEB_EDGE_IP_NAME="${WEB_EDGE_IP_NAME:-${prefix}-web-edge-ip}"
  WEB_EDGE_CERT_NAME="${WEB_EDGE_CERT_NAME:-${prefix}-web-edge-cert}"
  WEB_EDGE_NEG_NAME="${WEB_EDGE_NEG_NAME:-${prefix}-web-edge-neg}"
  WEB_EDGE_BACKEND_NAME="${WEB_EDGE_BACKEND_NAME:-${prefix}-web-edge-backend}"
  WEB_EDGE_URL_MAP_NAME="${WEB_EDGE_URL_MAP_NAME:-${prefix}-web-edge-map}"
  WEB_EDGE_HTTPS_PROXY_NAME="${WEB_EDGE_HTTPS_PROXY_NAME:-${prefix}-web-edge-https-proxy}"
  WEB_EDGE_HTTPS_RULE_NAME="${WEB_EDGE_HTTPS_RULE_NAME:-${prefix}-web-edge-https-rule}"

  API_EDGE_IP_NAME="${API_EDGE_IP_NAME:-${prefix}-api-edge-ip}"
  API_EDGE_CERT_NAME="${API_EDGE_CERT_NAME:-${prefix}-api-edge-cert}"
  API_EDGE_NEG_NAME="${API_EDGE_NEG_NAME:-${prefix}-api-edge-neg}"
  API_EDGE_BACKEND_NAME="${API_EDGE_BACKEND_NAME:-${prefix}-api-edge-backend}"
  API_EDGE_URL_MAP_NAME="${API_EDGE_URL_MAP_NAME:-${prefix}-api-edge-map}"
  API_EDGE_HTTPS_PROXY_NAME="${API_EDGE_HTTPS_PROXY_NAME:-${prefix}-api-edge-https-proxy}"
  API_EDGE_HTTPS_RULE_NAME="${API_EDGE_HTTPS_RULE_NAME:-${prefix}-api-edge-https-rule}"
}

resolve_network_settings() {
  USE_CUSTOM_VPC="${USE_CUSTOM_VPC:-true}"

  if is_true "${USE_CUSTOM_VPC}"; then
    require_vars NETWORK SUBNET
    ACTIVE_NETWORK="${NETWORK}"
    ACTIVE_SUBNET="${SUBNET}"
    NETWORK_MODE="custom"
  else
    require_vars DEFAULT_VPC_NETWORK
    ACTIVE_NETWORK="${DEFAULT_VPC_NETWORK}"
    ACTIVE_SUBNET="${DEFAULT_VPC_SUBNET:-}"
    NETWORK_MODE="default"
  fi
}

needs_private_vm_egress() {
  if [[ "${WORKER_RUNTIME:-worker-pools}" == "vm" ]]; then
    return 0
  fi

  if is_true "${OBSERVABILITY_ENABLED:-false}"; then
    return 0
  fi

  return 1
}

should_manage_nat_gateway() {
  if is_true "${USE_CUSTOM_VPC:-true}"; then
    return 0
  fi

  if needs_private_vm_egress; then
    return 0
  fi

  return 1
}

build_cloud_run_network_args() {
  local egress="${1:-private-ranges-only}"

  CLOUD_RUN_NETWORK_ARGS=()

  if [[ -n "${ACTIVE_NETWORK:-}" ]]; then
    CLOUD_RUN_NETWORK_ARGS+=(--network "${ACTIVE_NETWORK}")
  fi

  if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
    CLOUD_RUN_NETWORK_ARGS+=(--subnet "${ACTIVE_SUBNET}")
  fi

  CLOUD_RUN_NETWORK_ARGS+=(--vpc-egress "${egress}")
}

set_common_labels() {
  local component="${1:-runtime}"
  local labels=(
    "app=$(sanitize_label_value "${APP_NAME:-griidai}")"
    "env=$(sanitize_label_value "${ENVIRONMENT:-prod}")"
    "component=$(sanitize_label_value "${component}")"
    "managed_by=$(sanitize_label_value "${LABEL_MANAGED_BY:-deploy-scripts}")"
    "stack=$(sanitize_label_value "${LABEL_STACK:-serverless}")"
  )

  if [[ -n "${LABEL_OWNER:-}" ]]; then
    labels+=("owner=$(sanitize_label_value "${LABEL_OWNER}")")
  fi

  if [[ -n "${LABEL_COST_CENTER:-}" ]]; then
    labels+=("cost_center=$(sanitize_label_value "${LABEL_COST_CENTER}")")
  fi

  if [[ -n "${LABEL_BUSINESS_UNIT:-}" ]]; then
    labels+=("business_unit=$(sanitize_label_value "${LABEL_BUSINESS_UNIT}")")
  fi

  COMMON_LABELS="$(join_csv "${labels[@]}")"
}

set_memorystore_endpoint() {
  MEMORYSTORE_HOST="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(host)')"
  MEMORYSTORE_PORT="$(gcloud redis instances describe "${MEMORYSTORE_INSTANCE}" --region "${REGION}" --format='value(port)')"
}

set_redis_urls() {
  if [[ -n "${REDIS_AUTH_STRING:-}" ]]; then
    REDIS_PREFIX="redis://:${REDIS_AUTH_STRING}@"
  else
    REDIS_PREFIX="redis://"
  fi

  CELERY_BROKER_URL="${REDIS_PREFIX}${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}/0"
  CELERY_RESULT_BACKEND="${REDIS_PREFIX}${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}/1"
  REDIS_URL="${CELERY_RESULT_BACKEND}"
}

build_memorystore_redis_url() {
  local db="${1:-0}"

  if [[ -n "${REDIS_AUTH_STRING:-}" ]]; then
    printf 'redis://:%s@%s:%s/%s' \
      "$(urlencode "${REDIS_AUTH_STRING}")" \
      "${MEMORYSTORE_HOST}" \
      "${MEMORYSTORE_PORT}" \
      "${db}"
  else
    printf 'redis://%s:%s/%s' \
      "${MEMORYSTORE_HOST}" \
      "${MEMORYSTORE_PORT}" \
      "${db}"
  fi
}

set_cloudsql_refs() {
  SQL_CONNECTION_NAME="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(connectionName)')"
  SQL_PRIVATE_IP="$(gcloud sql instances describe "${SQL_INSTANCE_NAME}" --format='value(ipAddresses[0].ipAddress)')"
  SQL_DB_PASSWORD="$(gcloud secrets versions access latest --secret "${SQL_DB_PASSWORD_SECRET}")"
}

urlencode() {
  python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

set_postgres_env() {
  local encoded_password

  encoded_password="$(urlencode "${SQL_DB_PASSWORD}")"
  POSTGRES_PORT="${SQL_DATABASE_PORT:-5432}"
  POSTGRES_URL="postgresql://${SQL_DATABASE_USER}:${encoded_password}@${SQL_PRIVATE_IP}:${POSTGRES_PORT}/${SQL_DATABASE_NAME}"
}

ensure_secret_exists() {
  local secret_name="${1}"
  local placeholder="${2:-PLACEHOLDER=change-me}"
  local labels="${3:-}"

  if ! gcloud secrets describe "${secret_name}" >/dev/null 2>&1; then
    if [[ -n "${labels}" ]]; then
      printf '%s\n' "${placeholder}" | gcloud secrets create "${secret_name}" --replication-policy=automatic --labels "${labels}" --data-file=-
    else
      printf '%s\n' "${placeholder}" | gcloud secrets create "${secret_name}" --replication-policy=automatic --data-file=-
    fi
  elif [[ -n "${labels}" ]]; then
    gcloud secrets update "${secret_name}" --update-labels "${labels}" >/dev/null
  fi
}

upsert_secret_value() {
  local secret_name="${1}"
  local value="${2:-}"
  local labels="${3:-}"

  ensure_secret_exists "${secret_name}" "PLACEHOLDER=change-me" "${labels}"
  printf '%s' "${value}" | gcloud secrets versions add "${secret_name}" --data-file=- >/dev/null
}

ensure_service_account() {
  local name="${1}"
  local display_name="${2}"
  local description="${3:-}"
  local email="${name}@${PROJECT_ID}.iam.gserviceaccount.com"

  if ! gcloud iam service-accounts describe "${email}" >/dev/null 2>&1; then
    if [[ -n "${description}" ]]; then
      gcloud iam service-accounts create "${name}" --display-name "${display_name}" --description "${description}"
    else
      gcloud iam service-accounts create "${name}" --display-name "${display_name}"
    fi
  else
    if [[ -n "${description}" ]]; then
      gcloud iam service-accounts update "${email}" --display-name "${display_name}" --description "${description}" >/dev/null
    else
      gcloud iam service-accounts update "${email}" --display-name "${display_name}" >/dev/null
    fi
  fi
}

grant_project_role() {
  local member="${1}"
  local role="${2}"

  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member "${member}" \
    --role "${role}" \
    --quiet >/dev/null
}

grant_bucket_role() {
  local bucket_name="${1}"
  local member="${2}"
  local role="${3}"

  gcloud storage buckets add-iam-policy-binding "gs://${bucket_name}" \
    --member "${member}" \
    --role "${role}" >/dev/null
}

grant_secret_role() {
  local secret_name="${1}"
  local member="${2}"
  local role="${3:-roles/secretmanager.secretAccessor}"

  gcloud secrets add-iam-policy-binding "${secret_name}" \
    --member "${member}" \
    --role "${role}" >/dev/null
}

optional_secret_binding() {
  local env_name="${1}"
  local secret_name="${2:-}"

  if [[ -z "${secret_name}" ]]; then
    echo ""
    return 0
  fi

  if gcloud secrets describe "${secret_name}" >/dev/null 2>&1; then
    echo "${env_name}=${secret_name}:latest"
    return 0
  fi

  echo "Warning: secret ${secret_name} was not found, skipping ${env_name} injection." >&2
  echo ""
}

upsert_secret_file() {
  local secret_name="${1}"
  local file_path="${2}"
  local labels="${3:-}"

  ensure_secret_exists "${secret_name}" "placeholder" "${labels}"
  gcloud secrets versions add "${secret_name}" --data-file "${file_path}" >/dev/null
}

apply_cloudsql_labels() {
  local instance_name="${1}"
  local labels="${2:-}"

  if [[ -z "${labels}" ]]; then
    return 0
  fi

  if gcloud beta sql instances patch "${instance_name}" \
    --quiet \
    --update-labels "${labels}" >/dev/null 2>&1; then
    return 0
  fi

  echo "Warning: could not apply Cloud SQL labels to ${instance_name} with gcloud beta sql instances patch."
  echo "Warning: continue without labels on the Cloud SQL instance, or apply them manually later."
  return 0
}

ensure_service_networking() {
  if ! gcloud compute addresses describe "${SQL_PRIVATE_RANGE_NAME}" --global >/dev/null 2>&1; then
    gcloud compute addresses create "${SQL_PRIVATE_RANGE_NAME}" \
      --global \
      --purpose VPC_PEERING \
      --prefix-length "${SQL_PRIVATE_RANGE_PREFIX_LENGTH}" \
      --network "${ACTIVE_NETWORK}"
  fi

  if ! gcloud services vpc-peerings list \
    --network "${ACTIVE_NETWORK}" \
    --service servicenetworking.googleapis.com \
    --format='value(peering)' | grep -q .; then
    gcloud services vpc-peerings connect \
      --service servicenetworking.googleapis.com \
      --network "${ACTIVE_NETWORK}" \
      --ranges "${SQL_PRIVATE_RANGE_NAME}"
  fi
}

ensure_bucket_exists() {
  if ! gcloud storage buckets describe "gs://${DEPLOYMENT_BUCKET_NAME}" >/dev/null 2>&1; then
    gcloud storage buckets create "gs://${DEPLOYMENT_BUCKET_NAME}" \
      --location "${DEPLOYMENT_BUCKET_LOCATION:-${REGION}}" \
      --default-storage-class "${DEPLOYMENT_BUCKET_STORAGE_CLASS:-STANDARD}" \
      --uniform-bucket-level-access
  fi

  if [[ -n "${COMMON_LABELS:-}" ]]; then
    gcloud storage buckets update "gs://${DEPLOYMENT_BUCKET_NAME}" \
      --update-labels "${COMMON_LABELS}" >/dev/null
  fi
}

append_runtime_env() {
  local env_file="${1}"
  shift
  local line
  local key

  touch "${env_file}"

  for line in "$@"; do
    key="${line%%=*}"
    if [[ -n "${key}" ]]; then
      grep -v "^${key}=" "${env_file}" > "${env_file}.tmp" || true
      mv "${env_file}.tmp" "${env_file}"
    fi
    printf '%s\n' "${line}" >> "${env_file}"
  done
}

remove_env_keys() {
  local env_file="${1}"
  shift
  local key

  touch "${env_file}"

  for key in "$@"; do
    grep -v "^${key}=" "${env_file}" > "${env_file}.tmp" || true
    mv "${env_file}.tmp" "${env_file}"
  done
}

join_csv() {
  local IFS=","
  printf '%s' "$*"
}

join_non_empty_csv() {
  local values=()
  local value

  for value in "$@"; do
    if [[ -n "${value}" ]]; then
      values+=("${value}")
    fi
  done

  join_csv "${values[@]}"
}

yaml_quote() {
  python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "${1:-}"
}

render_env_file_yaml() {
  local env_file="${1}"
  local indent="${2:-12}"
  local indent_str
  local key
  local value

  indent_str="$(printf '%*s' "${indent}" '')"

  while IFS='=' read -r key value || [[ -n "${key:-}" ]]; do
    if [[ -z "${key:-}" ]]; then
      continue
    fi

    case "${key}" in
      \#*)
        continue
        ;;
    esac

    if [[ "${value}" =~ ^\".*\"$ ]] || [[ "${value}" =~ ^\'.*\'$ ]]; then
      value="${value:1:${#value}-2}"
    fi

    printf '%s- name: %s\n' "${indent_str}" "${key}"
    printf '%s  value: %s\n' "${indent_str}" "$(yaml_quote "${value}")"
  done < "${env_file}"
}

render_labels_yaml() {
  local csv_labels="${1}"
  local indent="${2:-4}"
  local indent_str
  local entry
  local key
  local value

  indent_str="$(printf '%*s' "${indent}" '')"

  IFS=',' read -r -a LABEL_ENTRIES <<< "${csv_labels}"
  for entry in "${LABEL_ENTRIES[@]}"; do
    key="${entry%%=*}"
    value="${entry#*=}"
    printf '%s%s: %s\n' "${indent_str}" "${key}" "$(yaml_quote "${value}")"
  done
}

write_run_monitoring_config() {
  local output_file="${1}"
  local monitoring_name="${2}"
  local port="${3}"
  local path="${4}"
  local interval="${5}"

  cat > "${output_file}" <<EOF
apiVersion: monitoring.googleapis.com/v1beta
kind: RunMonitoring
metadata:
  name: ${monitoring_name}
spec:
  endpoints:
    - port: ${port}
      path: ${path}
      interval: ${interval}
  targetLabels:
    metadata:
      - service
      - revision
      - configuration
EOF
}

resource_status() {
  if "$@" >/dev/null 2>&1; then
    printf 'present'
  else
    printf 'missing'
  fi
}

print_inventory_row() {
  local scope="$1"
  local resource_type="$2"
  local resource_name="$3"
  local status="$4"

  printf '%-22s %-24s %-48s %s\n' "${scope}" "${resource_type}" "${resource_name}" "${status}"
}

resource_exists() {
  if "$@" >/dev/null 2>&1; then
    return 0
  fi

  return 1
}
