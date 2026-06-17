#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

require_vars \
  APP_NAME ENVIRONMENT PROJECT_ID REGION MEMORYSTORE_INSTANCE WORKER_ENV_SECRET \
  ARTIFACT_REPO IMAGE_TAG RUNTIME_SA_NAME FLOWER_SERVICE_NAME FLOWER_RUN_MIN_INSTANCES \
  FLOWER_RUN_MAX_INSTANCES FLOWER_RUN_CPU FLOWER_RUN_MEMORY FLOWER_RUN_CONCURRENCY \
  FLOWER_RUN_TIMEOUT FLOWER_BASIC_AUTH_SECRET

set_project
set_image_refs
set_runtime_service_account
print_build_state_summary "workers" "workers / flower"
log_expected_image_ref "Flower" "${FLOWER_IMAGE}"
set_memorystore_endpoint
set_redis_urls
build_cloud_run_network_args "${FLOWER_VPC_EGRESS:-private-ranges-only}"
set_common_labels "flower"
FLOWER_BASIC_AUTH_VALUE="$(gcloud secrets versions access latest --secret "${FLOWER_BASIC_AUTH_SECRET}")"
GCS_SECRET_BINDING="$(optional_secret_binding "GCS_SERVICE_ACCOUNT_JSON" "${GCS_SERVICE_ACCOUNT_JSON_SECRET:-}")"
FLOWER_CONTAINER_SECRETS="${GCS_SECRET_BINDING}"
PROMETHEUS_MONITORING_TMP_FILE=""
TMP_SERVICE_FILE=""

TMP_ENV_FILE_BASE="$(mktemp)"
TMP_ENV_FILE="${TMP_ENV_FILE_BASE}.env"
mv "${TMP_ENV_FILE_BASE}" "${TMP_ENV_FILE}"
trap 'rm -f "${TMP_ENV_FILE}" "${PROMETHEUS_MONITORING_TMP_FILE:-}" "${TMP_SERVICE_FILE:-}"' EXIT

gcloud secrets versions access latest --secret "${WORKER_ENV_SECRET}" > "${TMP_ENV_FILE}"
remove_env_keys "${TMP_ENV_FILE}" \
  "GCS_KEY_PATH" \
  "GOOGLE_APPLICATION_CREDENTIALS" \
  "GCS_SERVICE_ACCOUNT_JSON" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL" \
  "GCP_PROJECT_ID" \
  "GCP_REGION" \
  "REDIS_HOST" \
  "REDIS_PORT" \
  "REDIS_URL" \
  "CELERY_BROKER_URL" \
  "CELERY_RESULT_BACKEND" \
  "FLOWER_BASIC_AUTH"
append_runtime_env "${TMP_ENV_FILE}" \
  "GCP_PROJECT_ID=${PROJECT_ID}" \
  "GCP_REGION=${REGION}" \
  "GCS_SIGNING_SERVICE_ACCOUNT_EMAIL=${RUNTIME_SA_EMAIL}" \
  "REDIS_HOST=${MEMORYSTORE_HOST}" \
  "REDIS_PORT=${MEMORYSTORE_PORT}" \
  "REDIS_URL=${REDIS_URL}" \
  "CELERY_BROKER_URL=${CELERY_BROKER_URL}" \
  "CELERY_RESULT_BACKEND=${CELERY_RESULT_BACKEND}" \
  "FLOWER_BASIC_AUTH=${FLOWER_BASIC_AUTH_VALUE}"

if is_true "${OBSERVABILITY_ENABLED:-false}"; then
  require_vars \
    PROMETHEUS_SIDECAR_IMAGE PROMETHEUS_FLOWER_CONFIG_SECRET \
    PROMETHEUS_FLOWER_SCRAPE_INTERVAL

  PROMETHEUS_MONITORING_TMP_FILE="$(mktemp)"
  TMP_SERVICE_FILE="$(mktemp)"
  write_run_monitoring_config \
    "${PROMETHEUS_MONITORING_TMP_FILE}" \
    "${FLOWER_SERVICE_NAME}-monitoring" \
    "5555" \
    "/metrics" \
    "${PROMETHEUS_FLOWER_SCRAPE_INTERVAL}"
  set_common_labels "secret-run-monitoring-flower"
  upsert_secret_file "${PROMETHEUS_FLOWER_CONFIG_SECRET}" "${PROMETHEUS_MONITORING_TMP_FILE}" "${COMMON_LABELS}"
  set_common_labels "flower"

  PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
  if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
    NETWORK_INTERFACE_JSON="$(printf '[{\"network\":\"%s\",\"subnetwork\":\"%s\"}]' "${ACTIVE_NETWORK}" "${ACTIVE_SUBNET}")"
  else
    NETWORK_INTERFACE_JSON="$(printf '[{\"network\":\"%s\"}]' "${ACTIVE_NETWORK}")"
  fi
  SECRET_ANNOTATIONS="rungmp-flower:projects/${PROJECT_NUMBER}/secrets/${PROMETHEUS_FLOWER_CONFIG_SECRET}"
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
  name: ${FLOWER_SERVICE_NAME}
  labels:
    cloud.googleapis.com/location: ${REGION}
$(render_labels_yaml "${COMMON_LABELS}" 4)
  annotations:
    run.googleapis.com/launch-stage: "ALPHA"
    run.googleapis.com/ingress: "${FLOWER_INGRESS:-all}"
spec:
  template:
    metadata:
      labels:
$(render_labels_yaml "${COMMON_LABELS}" 8)
      annotations:
        autoscaling.knative.dev/minScale: "${FLOWER_RUN_MIN_INSTANCES}"
        autoscaling.knative.dev/maxScale: "${FLOWER_RUN_MAX_INSTANCES}"
        run.googleapis.com/cpu-throttling: "false"
        run.googleapis.com/execution-environment: "gen2"
        run.googleapis.com/container-dependencies: "{\"collector\":[\"app\"]}"
        run.googleapis.com/network-interfaces: $(yaml_quote "${NETWORK_INTERFACE_JSON}")
        run.googleapis.com/vpc-access-egress: "${FLOWER_VPC_EGRESS:-private-ranges-only}"
        run.googleapis.com/sessionAffinity: "$(if is_true "${FLOWER_SESSION_AFFINITY:-true}"; then echo true; else echo false; fi)"
        run.googleapis.com/secrets: $(yaml_quote "${SECRET_ANNOTATIONS}")
    spec:
      containerConcurrency: ${FLOWER_RUN_CONCURRENCY}
      timeoutSeconds: ${FLOWER_RUN_TIMEOUT}
      serviceAccountName: ${RUNTIME_SA_EMAIL}
      containers:
        - name: app
          image: ${FLOWER_IMAGE}
          ports:
            - name: http1
              containerPort: 5555
          resources:
            limits:
              cpu: "${FLOWER_RUN_CPU}"
              memory: "${FLOWER_RUN_MEMORY}"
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
            secretName: rungmp-flower
            items:
              - key: latest
                path: config.yaml
  traffic:
    - latestRevision: true
      percent: 100
EOF

  echo "Deploying Flower Cloud Run service with Managed Service for Prometheus sidecar: ${FLOWER_SERVICE_NAME}"
  gcloud run services replace "${TMP_SERVICE_FILE}" --region "${REGION}"

  if is_true "${FLOWER_ALLOW_UNAUTHENTICATED:-false}"; then
    gcloud run services add-iam-policy-binding "${FLOWER_SERVICE_NAME}" \
      --region "${REGION}" \
      --member="allUsers" \
      --role="roles/run.invoker" >/dev/null 2>&1 || true
  else
    gcloud run services remove-iam-policy-binding "${FLOWER_SERVICE_NAME}" \
      --region "${REGION}" \
      --member="allUsers" \
      --role="roles/run.invoker" >/dev/null 2>&1 || true
  fi
else
  DEPLOY_CMD=(
    gcloud run deploy "${FLOWER_SERVICE_NAME}"
    --region "${REGION}"
    --platform managed
    --service-account "${RUNTIME_SA_EMAIL}"
    --concurrency "${FLOWER_RUN_CONCURRENCY}"
    --timeout "${FLOWER_RUN_TIMEOUT}"
    --min-instances "${FLOWER_RUN_MIN_INSTANCES}"
    --max-instances "${FLOWER_RUN_MAX_INSTANCES}"
    --execution-environment gen2
    --ingress "${FLOWER_INGRESS:-all}"
    --labels "${COMMON_LABELS}"
  )
  DEPLOY_CMD+=("${CLOUD_RUN_NETWORK_ARGS[@]}")

  if is_true "${FLOWER_ALLOW_UNAUTHENTICATED:-false}"; then
    DEPLOY_CMD+=(--allow-unauthenticated)
  else
    DEPLOY_CMD+=(--no-allow-unauthenticated)
  fi

  if is_true "${FLOWER_SESSION_AFFINITY:-true}"; then
    DEPLOY_CMD+=(--session-affinity)
  else
    DEPLOY_CMD+=(--no-session-affinity)
  fi

  DEPLOY_CMD+=(
    --container "app"
    --image "${FLOWER_IMAGE}"
    --port "5555"
    --cpu "${FLOWER_RUN_CPU}"
    --memory "${FLOWER_RUN_MEMORY}"
    --env-vars-file "${TMP_ENV_FILE}"
  )

  if [[ -n "${FLOWER_CONTAINER_SECRETS}" ]]; then
    DEPLOY_CMD+=(--set-secrets "${FLOWER_CONTAINER_SECRETS}")
  else
    DEPLOY_CMD+=(--clear-secrets)
  fi

  echo "Deploying Flower Cloud Run service: ${FLOWER_SERVICE_NAME}"
  "${DEPLOY_CMD[@]}"
fi

echo "Flower deployment complete."
log_cloud_run_service_release "Flower" "${FLOWER_SERVICE_NAME}" "${REGION}" "${FLOWER_IMAGE}"
