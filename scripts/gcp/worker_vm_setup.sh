#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${1:?Project ID is required}"
REGION="${2:?Region is required}"
WORKER_ENV_SECRET="${3:?Worker secret name is required}"
APP_DIR="${4:-/opt/griidai}"

echo "Installing Docker components on VM..."
sudo apt-get -o Acquire::ForceIPv4=true update -y
sudo apt-get -o Acquire::ForceIPv4=true install -y docker.io docker-compose-plugin curl python3
sudo systemctl enable --now docker

echo "Preparing application directories..."
sudo mkdir -p "${APP_DIR}" "${APP_DIR}/logs" "${APP_DIR}/workspaces" "${APP_DIR}/celery"
sudo chown -R "$USER":"$USER" "${APP_DIR}"

if [[ -f /tmp/docker-compose.workers.yml ]]; then
  mv /tmp/docker-compose.workers.yml "${APP_DIR}/docker-compose.workers.yml"
fi

ACCESS_TOKEN="$(curl -s -H 'Metadata-Flavor: Google' \
  'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')"

echo "Fetching worker env secret from Secret Manager..."
curl -s \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "https://secretmanager.googleapis.com/v1/projects/${PROJECT_ID}/secrets/${WORKER_ENV_SECRET}/versions/latest:access" \
  | python3 -c 'import base64, json, sys; print(base64.b64decode(json.load(sys.stdin)["payload"]["data"]).decode(), end="")' \
  > "${APP_DIR}/.env"

for key in GCS_KEY_PATH GOOGLE_APPLICATION_CREDENTIALS; do
  grep -v "^${key}=" "${APP_DIR}/.env" > "${APP_DIR}/.env.tmp" || true
  mv "${APP_DIR}/.env.tmp" "${APP_DIR}/.env"
done

if [[ -f /tmp/.env.runtime ]]; then
  while IFS= read -r line; do
    key="${line%%=*}"
    grep -v "^${key}=" "${APP_DIR}/.env" > "${APP_DIR}/.env.tmp" || true
    mv "${APP_DIR}/.env.tmp" "${APP_DIR}/.env"
    printf '%s\n' "${line}" >> "${APP_DIR}/.env"
  done < /tmp/.env.runtime
fi

echo "Authenticating Docker to Artifact Registry..."
echo "${ACCESS_TOKEN}" | sudo docker login -u oauth2accesstoken --password-stdin "https://${REGION}-docker.pkg.dev"

echo "Pulling and starting worker stack..."
sudo docker compose --env-file "${APP_DIR}/.env" -f "${APP_DIR}/docker-compose.workers.yml" pull
sudo docker compose --env-file "${APP_DIR}/.env" -f "${APP_DIR}/docker-compose.workers.yml" up -d

echo "Worker stack deployment complete."
sudo docker compose --env-file "${APP_DIR}/.env" -f "${APP_DIR}/docker-compose.workers.yml" ps
