# GCP Environment Cleanup Guide

## Safe default

The cleanup script does not remove the deployment bucket, so data is not deleted by accident.

## Preview

```bash
bash deploy/scripts/gcp/10_cleanup_environment_resources.sh deploy/env/preprod/config.env
```

## Execute

```bash
bash deploy/scripts/gcp/10_cleanup_environment_resources.sh deploy/env/preprod/config.env --execute
```

## Recommended order

1. Clean up `preprod` first if you are validating the flow.
2. Verify Cloud Run services, worker pools, Cloud SQL, Memorystore, and secrets are gone.
3. Delete the bucket contents manually only when you are sure the environment no longer needs stored data.
