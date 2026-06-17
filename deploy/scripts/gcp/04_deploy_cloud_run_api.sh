#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION MEMORYSTORE_INSTANCE APP_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUN_SERVICE_NAME RUN_MIN_INSTANCES RUN_MAX_INSTANCES \
  RUN_CPU RUN_MEMORY RUN_CONCURRENCY RUN_TIMEOUT RUNTIME_SA_NAME \
  SQL_INSTANCE_NAME SQL_DATABASE_NAME SQL_DATABASE_USER SQL_DATABASE_PORT \
  SQL_DB_PASSWORD_SECRET INTERNAL_TASK_UPDATE_TOKEN_SECRET DEPLOYMENT_BUCKET_NAME

set_project
set_image_refs
set_runtime_service_account
print_build_state_summary "api" "api"
log_expected_image_ref "API" "${API_IMAGE}"
set_memorystore_endpoint
set_redis_urls
set_cloudsql_refs
set_postgres_env
build_cloud_run_network_args "${RUN_VPC_EGRESS:-private-ranges-only}"
set_common_labels "api"
GCS_SECRET_BINDING="$(optional_secret_binding "GCS_SERVICE_ACCOUNT_JSON" "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}")"
APP_CONTAINER_SECRETS="${GCS_SECRET_BINDING}"
INTERNAL_TASK_UPDATE_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${INTERNAL_TASK_UPDATE_TOKEN_SECRET}")"
PROMETHEUS_METRICS_TOKEN_VALUE=""
PROMETHEUS_MONITORING_TMP_FILE=""
TMP_SERVICE_FILE=""
if is_true "${OBSERVABILITY_ENABLED:-false}" && [[ -n "${PROMETHEUS_METRICS_TOKEN_SECRET:-}" ]]; then
  PROMETHEUS_METRICS_TOKEN_VALUE="$(gcloud secrets versions access latest --secret "${PROMETHEUS_METRICS_TOKEN_SECRET}")"
fi

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}" "${PROMETHEUS_MONITORING_TMP_FILE:-}" "${TMP_SERVICE_FILE:-}"' EXIT

gcloud secrets versions access latest --secret "${APP_ENV_SECRET}" > "${TMP_ENV_FILE}"
# Load optional values from the synced app env so they can be re-injected safely
# after runtime-managed keys are normalized below.
set -a
# shellcheck disable=SC1090
source "${TMP_ENV_FILE}"
set +a
remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS" \
  "GCS_SERVICE_ACCOUNT_JSON" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL" \
  "BATCH_RUNNER_IMAGE_URI" \
  "GCP_PROJECT_ID" \
  "GCP_REGION" \
  "INTERNAL_TASK_UPDATE_TOKEN" \
  "PROMETHEUS_METRICS_TOKEN" \
  "POSTGRES_HOST" \
  "POSTGRES_PORT" \
  "POSTGRES_DB" \
  "POSTGRES_USER" \
  "POSTGRES_PASSWORD" \
  "POSTGRES_URL" \
  "REDIS_HOST" \
  "REDIS_PORT" \
  "REDIS_URL" \
  "CELERY_BROKER_URL" \
  "CELERY_RESULT_BACKEND" \
  "ALLOWED_ORIGINS" \
  "API_BASE_URL" \
  "FRONTEND_URL" \
  "VECTOR_TILE_SERVER_URL" \
  "RASTER_TILE_SERVER_URL" \
  "GCS_BUCKET" \
  "GCS_HMAC_ACCESS_KEY" \
  "GCS_HMAC_SECRET_KEY" \
  "DEV_INLINE_RASTER_TILES" \
  "TILE_AUTH_MODE"
append_runtime_env "${TMP_ENV_FILE}" \
  "GCP_PROJECT_ID=${PROJECT_ID}" \
  "GCP_REGION=${REGION}" \
  "BATCH_JOB_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "BATCH_RUNNER_IMAGE_URI=${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO}/${RUNNER_IMAGE_NAME:-${APP_NAME}-runner}:${RUNNER_IMAGE_TAG:-latest}" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "REDIS_URL=${REDIS_URL}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "POSTGRES_HOST=${SQL_PRIVATE_IP}" \
  "POSTGRES_PORT=${POSTGRES_PORT}" \
  "POSTGRES_DB=${SQL_DATABASE_NAME}" \
  "POSTGRES_USER=${SQL_DATABASE_USER}" \
  "POSTGRES_PASSWORD=${SQL_DB_PASSWORD}" \
  "POSTGRES_URL=${POSTGRES_URL}" \
  "INTERNAL_TASK_UPDATE_TOKEN=${INTERNAL_TASK_UPDATE_TOKEN_VALUE}" \
  "SQL_INSTANCE_CONNECTION_NAME=${SQL_CONNECTION_NAME}" \
  "ALLOWED_ORIGINS=${ALLOWED_ORIGINS_OVERRIDE:-${ALLOWED_ORIGINS:-}}" \
  "API_BASE_URL=${API_PUBLIC_BASE_URL:-${API_BASE_URL:-}}" \
  "FRONTEND_URL=${WEB_PUBLIC_BASE_URL:-${FRONTEND_URL:-}}" \
  "VECTOR_TILE_SERVER_URL=${VECTOR_TILE_PUBLIC_BASE_URL:-${VECTOR_TILE_SERVER_URL:-}}" \
  "RASTER_TILE_SERVER_URL=${RASTER_TILE_PUBLIC_BASE_URL:-${RASTER_TILE_SERVER_URL:-}}" \
  "GCS_BUCKET=${DEPLOYMENT_BUCKET_NAME}" \
  "GCS_HMAC_ACCESS_KEY=${GCS_HMAC_ACCESS_KEY:-}" \
  "GCS_HMAC_SECRET_KEY=${GCS_HMAC_SECRET_KEY:-}" \
  "DEV_INLINE_RASTER_TILES=${DEV_INLINE_RASTER_TILES:-}" \
  "TILE_AUTH_MODE=${TILE_AUTH_MODE:-}"

if [[ -n "${PROMETHEUS_METRICS_TOKEN_VALUE}" ]]; then
  append_runtime_env "${TMP_ENV_FILE}" \
    "PROMETHEUS_METRICS_TOKEN=${PROMETHEUS_METRICS_TOKEN_VALUE}"
fi

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  require_vars \
    PROMETHEUS_SIDECAR_IMAGE PROMETHEUS_API_CONFIG_SECRET \
    PROMETHEUS_API_SCRAPE_INTERVAL

  PROMETHEUS_MONITORING_TMP_FILE="$(mktemp)"
  TMP_SERVICE_FILE="$(mktemp)"
  write_run_monitoring_config \
    "${PROMETHEUS_MONITORING_TMP_FILE}" \
    "${RUN_SERVICE_NAME}-monitoring" \
    "8000" \
    "/metrics" \
    "${PROMETHEUS_API_SCRAPE_INTERVAL}"
  set_common_labels "secret-run-monitoring-api"
  upsert_secret_file "${PROMETHEUS_API_CONFIG_SECRET}" "${PROMETHEUS_MONITORING_TMP_FILE}" "${COMMON_LABELS}"
  set_common_labels "api"

  PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
  if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
    NETWORK_INTERFACE_JSON="$(printf '[{\"network\":\"%s\",\"subnetwork\":\"%s\"}]' "${ACTIVE_NETWORK}" "${ACTIVE_SUBNET}")"
  else
    NETWORK_INTERFACE_JSON="$(printf '[{\"network\":\"%s\"}]' "${ACTIVE_NETWORK}")"
  fi
  SECRET_ANNOTATIONS="rungmp-api:projects/${PROJECT_NUMBER}/secrets/${PROMETHEUS_API_CONFIG_SECRET}"
  GCS_SECRET_ENV_YAML=""

  if [[ -n "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}" ]] && gcloud secrets describe "${GCS_SERVICE_ACCOUNT_JSON_SECRET}" >/dev/null 2>&1; then
    SECRET_ANNOTATIONS="${SECRET_ANNOTATIONS},gcs-sa:projects/${PROJECT_NUMBER}/secrets/${GCS_SERVICE_ACCOUNT_JSON_SECRET}"
    GCS_SECRET_ENV_YAML="$(cat <<'EOF'
            - name: GCS_SERVICE_ACCOUNT_JSON
              valueFrom:
                secretKeyRef:
                  name: gcs-sa
                  key: latest
EOF
)"
  fi

  cat > "${TMP_SERVICE_FILE}" <<EOF
apiVersion: serving.knative.dev/v1
kind: Service
metadata:
  name: ${RUN_SERVICE_NAME}
  labels:
    cloud.googleapis.com/location: ${REGION}
$(render_labels_yaml "${COMMON_LABELS}" 4)
  annotations:
    run.googleapis.com/launch-stage: "ALPHA"
    run.googleapis.com/ingress: "${RUN_INGRESS:-all}"
spec:
  template:
    metadata:
      labels:
$(render_labels_yaml "${COMMON_LABELS}" 8)
      annotations:
        autoscaling.knative.dev/minScale: "${RUN_MIN_INSTANCES}"
        autoscaling.knative.dev/maxScale: "${RUN_MAX_INSTANCES}"
        run.googleapis.com/cpu-throttling: "false"
        run.googleapis.com/execution-environment: "gen2"
        run.googleapis.com/container-dependencies: "{\"collector\":[\"app\"]}"
        run.googleapis.com/network-interfaces: $(yaml_quote "${NETWORK_INTERFACE_JSON}")
        run.googleapis.com/vpc-access-egress: "${RUN_VPC_EGRESS:-private-ranges-only}"
        run.googleapis.com/secrets: $(yaml_quote "${SECRET_ANNOTATIONS}")
    spec:
      containerConcurrency: ${RUN_CONCURRENCY}
      timeoutSeconds: ${RUN_TIMEOUT}
      serviceAccountName: ${RUNTIME_SA_EMAIL}
      containers:
        - name: app
          image: ${API_IMAGE}
          ports:
            - name: http1
              containerPort: 8000
          resources:
            limits:
              cpu: "${RUN_CPU}"
              memory: "${RUN_MEMORY}"
          env:
$(render_env_file_yaml "${TMP_ENV_FILE}" 12)
${GCS_SECRET_ENV_YAML}
        - name: collector
          image: ${PROMETHEUS_SIDECAR_IMAGE}
          volumeMounts:
            - name: rungmp-config
              mountPath: /etc/rungmp/
      volumes:
        - name: rungmp-config
          secret:
            secretName: rungmp-api
            items:
              - key: latest
                path: config.yaml
  traffic:
    - latestRevision: true
      percent: 100
EOF

  echo "Deploying Cloud Run service with Managed Service for Prometheus sidecar: ${RUN_SERVICE_NAME}"
  gcloud run services replace "${TMP_SERVICE_FILE}" --region "${REGION}"

  if is_true "${ALLOW_UNAUTHENTICATED:-true}"; then
    gcloud run services add-iam-policy-binding "${RUN_SERVICE_NAME}" \
      --region "${REGION}" \
      --member="allUsers" \
      --role="roles/run.invoker" >/dev/null 2>&1 || true
  else
    gcloud run services remove-iam-policy-binding "${RUN_SERVICE_NAME}" \
      --region "${REGION}" \
      --member="allUsers" \
      --role="roles/run.invoker" >/dev/null 2>&1 || true
  fi
else
  DEPLOY_CMD=(
    gcloud run deploy "${RUN_SERVICE_NAME}"
    --region "${REGION}"
    --platform managed
    --service-account "${RUNTIME_SA_EMAIL}"
    --concurrency "${RUN_CONCURRENCY}"
    --timeout "${RUN_TIMEOUT}"
    --min-instances "${RUN_MIN_INSTANCES}"
    --max-instances "${RUN_MAX_INSTANCES}"
    --execution-environment gen2
    --ingress "${RUN_INGRESS:-all}"
    --labels "${COMMON_LABELS}"
  )
  DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

  if is_true "${ALLOW_UNAUTHENTICATED:-true}"; then
    DEPLOY_CMD+=(--allow-unauthenticated)
  else
    DEPLOY_CMD+=(--no-allow-unauthenticated)
  fi

  DEPLOY_CMD+=(
    --container "app"
    --image "${API_IMAGE}"
    --port "8000"
    --cpu "${RUN_CPU}"
    --memory "${RUN_MEMORY}"
    --env-vars-file "${TMP_ENV_FILE}"
  )

  if [[ -n "${APP_CONTAINER_SECRETS}" ]]; then
    DEPLOY_CMD+=(--set-secrets "${APP_CONTAINER_SECRETS}")
  else
    DEPLOY_CMD+=(--clear-secrets)
  fi

  echo "Deploying Cloud Run service: ${RUN_SERVICE_NAME}"
  "${DEPLOY_CMD[@]}"
fi

RUN_SERVICE_URL="$(gcloud run services describe "${RUN_SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"

echo "Cloud Run deployment complete."
echo "Redis endpoint in use: ${MEMORYSTORE_HOST}:${MEMORYSTORE_PORT}"
echo "Cloud SQL private IP in use: ${SQL_PRIVATE_IP}"
echo "GCS bucket in use: ${DEPLOYMENT_BUCKET_NAME}"
log_cloud_run_service_release "API" "${RUN_SERVICE_NAME}" "${REGION}" "${API_IMAGE}"
