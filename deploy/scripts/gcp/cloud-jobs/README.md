# Cloud Jobs

These scripts run one-off Cloud Run jobs that use the existing environment-aware
GCP deploy configuration under `deploy/scripts/gcp`.

## Admin Job

The admin job runs database migrations and initial seeders with the
`griidai-runner` image. It reuses the current environment's:

- runtime service account
- private VPC settings
- Cloud SQL private IP connection
- Redis settings
- synced `app.env` from Secret Manager

It runs the existing entrypoint:

```bash
/app/scripts/bootstrap/admin_entrypoint.sh
```

That entrypoint performs:

1. `alembic upgrade head`
2. role seeding
3. optional admin-user seeding
4. job-template seeding
5. system-tool seeding
6. dependency-registry seeding
7. system-config seeding

## Scripts

- `01_deploy_admin_job.sh`
  Deploy or update the Cloud Run admin job definition for an environment.
- `02_execute_admin_job.sh`
  Execute the already-deployed admin job and wait for completion.
- `03_run_admin_job.sh`
  Convenience wrapper that deploys first, then executes.

## Prerequisite

The runner image must already exist in Artifact Registry for the target
environment. Build it first with:

```bash
bash deploy/scripts/gcp/17_build_and_deploy_cloud_run_jobs.sh <env>
```

Example for dev:

```bash
bash deploy/scripts/gcp/17_build_and_deploy_cloud_run_jobs.sh dev
```

## Usage

Deploy and execute for an environment:

```bash
bash deploy/scripts/gcp/cloud-jobs/03_run_admin_job.sh dev
```

Or as two separate steps:

```bash
bash deploy/scripts/gcp/cloud-jobs/01_deploy_admin_job.sh dev
bash deploy/scripts/gcp/cloud-jobs/02_execute_admin_job.sh dev
```

## Optional Admin User Seed

If you want the admin job to also create the initial admin user, provide these
environment variables when you run it:

```bash
ADMIN_EMAIL=admin@griidai.com \
ADMIN_PASSWORD='StrongPassword123!' \
ADMIN_FIRST_NAME=Admin \
ADMIN_LAST_NAME=User \
bash deploy/scripts/gcp/cloud-jobs/03_run_admin_job.sh dev
```

If `ADMIN_EMAIL` or `ADMIN_PASSWORD` is omitted, the admin-user creation step is
skipped and only the standard roles plus platform seed data are applied.
