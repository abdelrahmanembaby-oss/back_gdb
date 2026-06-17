# GitHub Actions Variables And Secrets

## Recommended GitHub environments

Create separate GitHub environments:

- `prod`
- `preprod`

Apply the same split to both backend and frontend repositories.

Current GCP project recommendation:

- GitHub environment `preprod` -> project `griidai-pre-prod`
- GitHub environment `prod` -> project `griidai-prod`

## Required secrets

- `GCP_WIF_PROVIDER`
- `GCP_DEPLOYER_SERVICE_ACCOUNT`
- `GH_FRONTEND_REPO_READ_TOKEN`

These should point to the environment-specific provider and deployer service account created by:

```bash
bash deploy/scripts/gcp/07_bootstrap_github_actions_identity.sh deploy/env/prod/config.env
```

`GH_FRONTEND_REPO_READ_TOKEN` is needed only when the backend workflow also checks out the private `GriidAi-Frontend` repository to build the `web` image as part of `03_build_and_push_images.sh`.

## Required variables

- `GCP_PROJECT_ID`
- `GCP_REGION`
- `GCP_ARTIFACT_REPO`
- `GCP_RUNTIME_SA_NAME`
- `GCP_WEB_SERVICE_NAME`
- `GCP_WEB_RUN_MIN_INSTANCES`
- `GCP_WEB_RUN_MAX_INSTANCES`
- `GCP_WEB_RUN_CPU`
- `GCP_WEB_RUN_MEMORY`
- `GCP_WEB_RUN_CONCURRENCY`
- `GCP_WEB_INGRESS`
- `GCP_WEB_VPC_EGRESS`
- `GCP_WEB_ALLOW_UNAUTHENTICATED`
- `GCP_FRONTEND_API_BASE_URL`
- `GCP_WEB_BUILD_ENV_SECRET`
- `GCP_NETWORK`
- `GCP_SUBNET`
- `GCP_GITHUB_OWNER`
- `GCP_FRONTEND_REPO`
- `PREPROD_BUILD_IMAGES`
- `PREPROD_FRONTEND_REF`

## Preprod image build automation

The backend repo now includes:

- `.github/workflows/build-preprod-images.yml`

This workflow:

- runs when a pull request is merged into `preprod`
- checks the boolean GitHub environment variable `PREPROD_BUILD_IMAGES`
- if `PREPROD_BUILD_IMAGES=true`, it runs:

```bash
bash deploy/scripts/gcp/03_build_and_push_images.sh deploy/env/preprod/config.env all
```

- checks out the frontend repository as well, because the `all` build target depends on `../GriidAi-Frontend`

Recommended `preprod` environment variables for this workflow:

- `PREPROD_BUILD_IMAGES=true`
- `PREPROD_FRONTEND_REF=preprod`
- `GCP_GITHUB_OWNER=TGX2023`
- `GCP_FRONTEND_REPO=GriidAi-Frontend`

Set `PREPROD_BUILD_IMAGES=false` whenever you want PR merges into `preprod` to skip the image build without deleting the workflow.

## Important alignment

The repo or environment variables in GitHub Actions must match the chosen `deploy/env/<environment>/config.env` file exactly. Do not reuse `prod` values for `preprod`, especially for:

- Artifact Registry repo
- runtime service account
- deployer service account
- Secret Manager secret names
- Cloud Run service names
- network and subnet values

## Identity boundary

Keep the GitHub Actions deployer service account separate from the shared runtime service account. The deployment flow is intentionally designed that way even though the runtime side uses one service account per environment.
