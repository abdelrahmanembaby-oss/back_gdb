#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/_common.sh"

CONFIG_FILE="${1:-${SCRIPT_DIR}/config.env.example}"

load_config "${CONFIG_FILE}"
require_vars \
  PROJECT_ID GITHUB_OWNER GITHUB_REPO GITHUB_FRONTEND_REPO WIF_POOL_ID \
  WIF_PROVIDER_ID DEPLOYER_SA_NAME RUNTIME_SA_NAME

set_project
set_deployer_service_account
set_runtime_service_account
set_deployer_service_account_metadata

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"

if ! gcloud iam workload-identity-pools describe "${WIF_POOL_ID}" --location global >/dev/null 2>&1; then
  gcloud iam workload-identity-pools create "${WIF_POOL_ID}" \
    --location global \
    --display-name "GitHub Actions ${ENVIRONMENT} Pool"
fi

if ! gcloud iam workload-identity-pools providers describe "${WIF_PROVIDER_ID}" \
  --location global \
  --workload-identity-pool "${WIF_POOL_ID}" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools providers create-oidc "${WIF_PROVIDER_ID}" \
    --location global \
    --workload-identity-pool "${WIF_POOL_ID}" \
    --display-name "GitHub Actions ${ENVIRONMENT} Provider" \
    --issuer-uri "https://token.actions.githubusercontent.com" \
    --attribute-mapping "google.subject=assertion.sub,attribute.actor=assertion.actor,attribute.repository=assertion.repository,attribute.repository_owner=assertion.repository_owner,attribute.ref=assertion.ref" \
    --attribute-condition "assertion.repository_owner=='${GITHUB_OWNER}'"
fi

ensure_service_account "${DEPLOYER_SA_NAME}" "${DEPLOYER_SA_DISPLAY_NAME}" "${DEPLOYER_SA_DESCRIPTION}"

for role in \
  roles/artifactregistry.writer \
  roles/cloudbuild.builds.editor \
  roles/run.admin \
  roles/compute.instanceAdmin.v1 \
  roles/compute.osAdminLogin \
  roles/iap.tunnelResourceAccessor \
  roles/secretmanager.secretAccessor \
  roles/secretmanager.secretVersionAdder; do
  grant_project_role "serviceAccount:${DEPLOYER_SA_EMAIL}" "${role}"
done

gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA_EMAIL}" \
  --member "serviceAccount:${DEPLOYER_SA_EMAIL}" \
  --role "roles/iam.serviceAccountUser" \
  --quiet >/dev/null

gcloud iam service-accounts add-iam-policy-binding "${DEPLOYER_SA_EMAIL}" \
  --role "roles/iam.workloadIdentityUser" \
  --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_REPO}" \
  --quiet >/dev/null

gcloud iam service-accounts add-iam-policy-binding "${DEPLOYER_SA_EMAIL}" \
  --role "roles/iam.workloadIdentityUser" \
  --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/attribute.repository/${GITHUB_OWNER}/${GITHUB_FRONTEND_REPO}" \
  --quiet >/dev/null

echo "GitHub Actions identity bootstrap complete."
echo "Workload Identity Provider:"
echo "projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL_ID}/providers/${WIF_PROVIDER_ID}"
echo "Deployer service account: ${DEPLOYER_SA_EMAIL}"
echo "Deployer SA display name: ${DEPLOYER_SA_DISPLAY_NAME}"
echo "Deployer SA description: ${DEPLOYER_SA_DESCRIPTION}"
