#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env}"
BUILD_TARGET="${2:-all}"

load_config "${CONFIG_FILE}"
require_vars PROJECT_ID REGION ARTIFACT_REPO IMAGE_TAG BUILD_CONTEXT API_DOCKERFILE CELERY_DOCKERFILE FLOWER_DOCKERFILE
set_project
set_image_refs

for dockerfile in "${API_DOCKERFILE}" "${CELERY_DOCKERFILE}" "${FLOWER_DOCKERFILE}"; do
  if [[ ! -f "${dockerfile}" ]]; then
    echo "Dockerfile not found: ${dockerfile}"
    exit 1
  fi
done

if [[ "${BUILD_TARGET}" == "web" || "${BUILD_TARGET}" == "all" ]]; then
  require_vars WEB_BUILD_CONTEXT WEB_DOCKERFILE FRONTEND_API_BASE_URL WEB_BUILD_ENV_SECRET
  if [[ ! -f "${WEB_DOCKERFILE}" ]]; then
    echo "Frontend Dockerfile not found: ${WEB_DOCKERFILE}"
    exit 1
  fi
fi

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
  echo "Building and pushing API image (${API_DOCKERFILE}): ${API_IMAGE}"
  submit_docker_build "${API_IMAGE}" "${API_DOCKERFILE}" "${BUILD_CONTEXT}"
}

build_workers() {
  echo "Building and pushing Celery image (${CELERY_DOCKERFILE}): ${CELERY_IMAGE}"
  submit_docker_build "${CELERY_IMAGE}" "${CELERY_DOCKERFILE}" "${BUILD_CONTEXT}"

  echo "Building and pushing Flower image (${FLOWER_DOCKERFILE}): ${FLOWER_IMAGE}"
  submit_docker_build "${FLOWER_IMAGE}" "${FLOWER_DOCKERFILE}" "${BUILD_CONTEXT}"
}

build_web() {
  local tmp_web_context
  local web_dockerfile_name

  tmp_web_context="$(mktemp -d)"
  web_dockerfile_name="$(basename "${WEB_DOCKERFILE}")"

  cp -R "${WEB_BUILD_CONTEXT}/." "${tmp_web_context}/"
  rm -rf "${tmp_web_context}/node_modules" "${tmp_web_context}/.git"

  gcloud secrets versions access latest --secret "${WEB_BUILD_ENV_SECRET}" > "${tmp_web_context}/.env.production"
  append_runtime_env "${tmp_web_context}/.env.production" \
    "VITE_API_BASE_URL=${FRONTEND_API_BASE_URL}"

  echo "Building and pushing Frontend image (${WEB_DOCKERFILE}): ${WEB_IMAGE}"
  submit_docker_build "${WEB_IMAGE}" "${web_dockerfile_name}" "${tmp_web_context}"

  rm -rf "${tmp_web_context}"
}

case "${BUILD_TARGET}" in
  api)
    build_api
    ;;
  workers)
    build_workers
    ;;
  all)
    build_api
    build_workers
    build_web
    ;;
  web)
    build_web
    ;;
  *)
    echo "Invalid build target: ${BUILD_TARGET}"
    echo "Expected one of: api, workers, web, all"
    exit 1
    ;;
esac

echo "Image build + push complete."
