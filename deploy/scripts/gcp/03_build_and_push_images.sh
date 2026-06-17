#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"
BUILD_TARGET="${2:-all}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID REGION ARTIFACT_REPO IMAGE_TAG BUILD_CONTEXT API_DOCKERFILE \
  CELERY_DOCKERFILE FLOWER_DOCKERFILE

detect_git_sha() {
  local repo_path="${1}"

  if git -C "${repo_path}" rev-parse --short=12 HEAD >/dev/null 2>&1; then
    git -C "${repo_path}" rev-parse --short=12 HEAD
  else
    echo "unknown"
  fi
}

components_for_target() {
  case "${1}" in
    api)
      echo "api"
      ;;
    workers)
      echo "workers"
      ;;
    web)
      echo "web"
      ;;
    tiles)
      echo "tiles"
      ;;
    all)
      echo "api,workers,web,tiles"
      ;;
    *)
      echo ""
      ;;
  esac
}

set_project

BUILD_CREATED_AT_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
BACKEND_SOURCE_SHA="$(detect_git_sha "${REPO_ROOT}")"
FRONTEND_SOURCE_SHA="$(detect_git_sha "${REPO_ROOT}/../GriidAi-Frontend")"
LAST_BUILD_TARGET="${BUILD_TARGET}"
BUILT_COMPONENTS="$(components_for_target "${BUILD_TARGET}")"

if [[ "${IMAGE_TAG}" == "latest" ]]; then
  DEPLOY_IMAGE_TAG="$(date -u +%Y%m%d-%H%M%S)-${BACKEND_SOURCE_SHA}"
else
  DEPLOY_IMAGE_TAG="${IMAGE_TAG}"
fi

set_image_refs

echo "Build timestamp (UTC): ${BUILD_CREATED_AT_UTC}"
echo "Backend commit for build: ${BACKEND_SOURCE_SHA}"
echo "Frontend commit for build: ${FRONTEND_SOURCE_SHA}"
echo "Build target: ${BUILD_TARGET}"
echo "Deploy image tag for this build: ${DEPLOY_IMAGE_TAG}"
echo "Build state file to update on success: ${BUILD_STATE_FILE}"

submit_docker_build() {
  local image_ref="$1"
  local dockerfile="$2"
  local build_context="$3"
  local dockerfile_in_workspace="${dockerfile}"
  local config_file

  if [[ "${build_context}" != "." && "${dockerfile}" == "${build_context}/"* ]]; then
    dockerfile_in_workspace="${dockerfile#${build_context}/}"
  fi

  config_file="$(mktemp)"

  cat > "${config_file}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args:
      - build
      - -f
      - ${dockerfile_in_workspace}
      - -t
      - ${image_ref}
      - .
images:
  - ${image_ref}
EOF

  gcloud builds submit "${build_context}" \
    --region "${REGION}" \
    --config "${config_file}"

  rm -f "${config_file}"
}

build_api() {
  echo "Building API image: ${API_IMAGE}"
  submit_docker_build "${API_IMAGE}" "${API_DOCKERFILE}" "${BUILD_CONTEXT}"
  log_expected_image_ref "API" "${API_IMAGE}"
}

build_workers() {
  echo "Building Celery image: ${CELERY_IMAGE}"
  submit_docker_build "${CELERY_IMAGE}" "${CELERY_DOCKERFILE}" "${BUILD_CONTEXT}"
  log_expected_image_ref "Celery" "${CELERY_IMAGE}"

  echo "Building Flower image: ${FLOWER_IMAGE}"
  submit_docker_build "${FLOWER_IMAGE}" "${FLOWER_DOCKERFILE}" "${BUILD_CONTEXT}"
  log_expected_image_ref "Flower" "${FLOWER_IMAGE}"
}

build_web() {
  local tmp_web_context
  local web_dockerfile_name

  require_vars WEB_BUILD_CONTEXT WEB_DOCKERFILE WEB_BUILD_ENV_SECRET FRONTEND_API_BASE_URL

  tmp_web_context="$(mktemp -d)"
  web_dockerfile_name="$(basename "${WEB_DOCKERFILE}")"

  cp -R "${WEB_BUILD_CONTEXT}/." "${tmp_web_context}/"
  rm -rf "${tmp_web_context}/node_modules" "${tmp_web_context}/.git"

  gcloud secrets versions access latest --secret "${WEB_BUILD_ENV_SECRET}" > "${tmp_web_context}/.env.production"
  append_runtime_env "${tmp_web_context}/.env.production" \
    "VITE_API_BASE_URL=${FRONTEND_API_BASE_URL}" \
    "VITE_FRONTEND_COMMIT_SHA=${FRONTEND_SOURCE_SHA}" \
    "VITE_BACKEND_COMMIT_SHA=${BACKEND_SOURCE_SHA}" \
    "VITE_APP_ENV=${WEB_APP_ENV}"

  if [[ -n "${HELP_CENTER_PUBLIC_BASE_URL:-}" ]]; then
    append_runtime_env "${tmp_web_context}/.env.production" \
      "VITE_HELP_CENTER_BASE_URL=${HELP_CENTER_PUBLIC_BASE_URL}"
  fi

  echo "Building frontend image: ${WEB_IMAGE}"
  submit_docker_build "${WEB_IMAGE}" "${web_dockerfile_name}" "${tmp_web_context}"
  log_expected_image_ref "Frontend" "${WEB_IMAGE}"

  rm -rf "${tmp_web_context}"
}

build_tiles() {
  require_vars TITILER_BASE_IMAGE

  echo "Building vector tiles gateway image: ${VECTOR_GATEWAY_IMAGE}"
  submit_docker_build \
    "${VECTOR_GATEWAY_IMAGE}" \
    "${REPO_ROOT}/tileserver/vectortiles/services/gateway/Dockerfile" \
    "${REPO_ROOT}/tileserver"
  log_expected_image_ref "Vector gateway" "${VECTOR_GATEWAY_IMAGE}"

  echo "Building raster origin image: ${RASTER_ORIGIN_IMAGE}"
  gcloud builds submit "${REPO_ROOT}/tileserver/rastertiles/origin_service" \
    --region "${REGION}" \
    --config "${REPO_ROOT}/tileserver/rastertiles/deploy/cloudbuild-origin.yaml" \
    --substitutions "_IMAGE=${RASTER_ORIGIN_IMAGE},_TITILER_BASE_IMAGE=${TITILER_BASE_IMAGE}"
  log_expected_image_ref "Raster origin" "${RASTER_ORIGIN_IMAGE}"

  echo "Building raster gateway image: ${RASTER_GATEWAY_IMAGE}"
  submit_docker_build \
    "${RASTER_GATEWAY_IMAGE}" \
    "${REPO_ROOT}/tileserver/rastertiles/gateway_service/Dockerfile" \
    "${REPO_ROOT}/tileserver"
  log_expected_image_ref "Raster gateway" "${RASTER_GATEWAY_IMAGE}"
}

case "${BUILD_TARGET}" in
  api)
    build_api
    ;;
  workers)
    build_workers
    ;;
  web)
    build_web
    ;;
  tiles)
    build_tiles
    ;;
  all)
    build_api
    build_workers
    build_web
    build_tiles
    ;;
  *)
    echo "Invalid build target: ${BUILD_TARGET}"
    echo "Expected one of: api, workers, web, tiles, all"
    exit 1
    ;;
esac

persist_build_state

echo "Image build + push complete."
echo "Recorded deploy image tag: ${DEPLOY_IMAGE_TAG}"
echo "Recorded build components: ${BUILT_COMPONENTS}"
echo "Recorded build state file: ${BUILD_STATE_FILE}"
