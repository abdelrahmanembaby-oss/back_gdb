#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
resolve_network_settings

if ! is_true "${OBSERVABILITY_ENABLED:-false}"; then
  echo "Observability stack disabled for ${ENVIRONMENT}; skipping Grafana deployment."
  exit 0
fi

require_vars \
  PROJECT_ID ZONE RUNTIME_SA_NAME GRAFANA_ADMIN_PASSWORD_SECRET \
  OBSERVABILITY_VM_NAME OBSERVABILITY_MACHINE_TYPE OBSERVABILITY_DISK_SIZE_GB \
  OBSERVABILITY_IMAGE_FAMILY OBSERVABILITY_IMAGE_PROJECT OBSERVABILITY_NETWORK_TAG \
  GRAFANA_IMAGE GRAFANA_HTTP_PORT GRAFANA_ADMIN_USER GRAFANA_DEFAULT_ORG_ROLE

set_project
set_runtime_service_account
set_common_labels "observability"

GRAFANA_ADMIN_PASSWORD_VALUE="$(gcloud secrets versions access latest --secret "${GRAFANA_ADMIN_PASSWORD_SECRET}")"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

GRAFANA_DATASOURCES_FILE="${TMP_DIR}/datasources.yml"
STARTUP_SCRIPT_FILE="${TMP_DIR}/startup.sh"

cat > "${GRAFANA_DATASOURCES_FILE}" <<EOF
apiVersion: 1

datasources:
  - name: Google Cloud Monitoring
    uid: gcp-monitoring
    type: stackdriver
    access: proxy
    isDefault: true
    editable: false
    jsonData:
      authenticationType: gce
      defaultProject: ${PROJECT_ID}
EOF

GRAFANA_DATASOURCES_B64="$(base64 < "${GRAFANA_DATASOURCES_FILE}" | tr -d '\n')"
GRAFANA_ADMIN_PASSWORD_B64="$(printf '%s' "${GRAFANA_ADMIN_PASSWORD_VALUE}" | base64 | tr -d '\n')"

cat > "${STARTUP_SCRIPT_FILE}" <<EOF
#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y ca-certificates curl docker.io
systemctl enable --now docker

mkdir -p \
  /opt/griidai-observability/grafana/provisioning/datasources \
  /var/lib/grafana/plugins

chown -R 472:472 /var/lib/grafana
chmod 755 /var/lib/grafana

printf '%s' '${GRAFANA_DATASOURCES_B64}' | base64 -d > /opt/griidai-observability/grafana/provisioning/datasources/datasources.yml

GRAFANA_ADMIN_PASSWORD="\$(printf '%s' '${GRAFANA_ADMIN_PASSWORD_B64}' | base64 -d)"

docker rm -f griidai-grafana >/dev/null 2>&1 || true
docker pull "${GRAFANA_IMAGE}"
docker run -d \
  --name griidai-grafana \
  --restart unless-stopped \
  -p 127.0.0.1:${GRAFANA_HTTP_PORT}:3000 \
  -v /var/lib/grafana:/var/lib/grafana \
  -v /opt/griidai-observability/grafana/provisioning:/etc/grafana/provisioning:ro \
  -e GF_SECURITY_ADMIN_USER="${GRAFANA_ADMIN_USER}" \
  -e GF_SECURITY_ADMIN_PASSWORD="\${GRAFANA_ADMIN_PASSWORD}" \
  -e GF_USERS_ALLOW_SIGN_UP=false \
  -e GF_AUTH_ANONYMOUS_ENABLED=false \
  -e GF_USERS_DEFAULT_ORG_ROLE="${GRAFANA_DEFAULT_ORG_ROLE}" \
  "${GRAFANA_IMAGE}"
EOF

if ! gcloud compute firewall-rules describe "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh" >/dev/null 2>&1; then
  echo "Creating IAP SSH firewall rule for observability VM..."
  gcloud compute firewall-rules create "${OBSERVABILITY_NETWORK_TAG}-allow-iap-ssh" \
    --network "${ACTIVE_NETWORK}" \
    --allow tcp:22 \
    --source-ranges "35.235.240.0/20" \
    --target-tags "${OBSERVABILITY_NETWORK_TAG}"
fi

INSTANCE_NETWORK_ARGS=(--network "${ACTIVE_NETWORK}")
if [[ -n "${ACTIVE_SUBNET:-}" ]]; then
  INSTANCE_NETWORK_ARGS=(--subnet "${ACTIVE_SUBNET}")
fi

if gcloud compute instances describe "${OBSERVABILITY_VM_NAME}" --zone "${ZONE}" >/dev/null 2>&1; then
  echo "Updating observability VM startup script: ${OBSERVABILITY_VM_NAME}"
  gcloud compute instances add-metadata "${OBSERVABILITY_VM_NAME}" \
    --zone "${ZONE}" \
    --metadata-from-file startup-script="${STARTUP_SCRIPT_FILE}"
  echo "Restarting observability VM to apply updated Grafana config..."
  gcloud compute instances reset "${OBSERVABILITY_VM_NAME}" --zone "${ZONE}"
else
  echo "Creating observability VM: ${OBSERVABILITY_VM_NAME}"
  gcloud compute instances create "${OBSERVABILITY_VM_NAME}" \
    --zone "${ZONE}" \
    --machine-type "${OBSERVABILITY_MACHINE_TYPE}" \
    --boot-disk-size "${OBSERVABILITY_DISK_SIZE_GB}" \
    --boot-disk-type "pd-balanced" \
    --image-family "${OBSERVABILITY_IMAGE_FAMILY}" \
    --image-project "${OBSERVABILITY_IMAGE_PROJECT}" \
    --no-address \
    --service-account "${RUNTIME_SA_EMAIL}" \
    --scopes "cloud-platform" \
    --tags "${OBSERVABILITY_NETWORK_TAG}" \
    --labels "${COMMON_LABELS}" \
    "${INSTANCE_NETWORK_ARGS[@]}" \
    --metadata-from-file startup-script="${STARTUP_SCRIPT_FILE}"
fi

echo
echo "Grafana deployment complete."
echo "Managed Service for Prometheus collectors run inside the API and Flower Cloud Run services."
echo "Grafana tunnel command:"
echo "  gcloud compute ssh ${OBSERVABILITY_VM_NAME} --zone ${ZONE} --tunnel-through-iap -- -L ${GRAFANA_HTTP_PORT}:localhost:${GRAFANA_HTTP_PORT}"
echo "Grafana URL after tunnel: http://localhost:${GRAFANA_HTTP_PORT}"
