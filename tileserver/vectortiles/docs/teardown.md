# Teardown Guide

Use this when you want to clean up resources created by `deploy/deploy.sh`.

## Script

- `deploy/destroy.sh`

## Always removed by default

- Cloud Run service: `GATEWAY_SERVICE`
- Cloud Run service: `ORIGIN_SERVICE`
- Bucket IAM binding: `roles/storage.objectViewer` for origin service account on bucket resolved by `PMTILES_BUCKET_SECRET`
- Secrets (default behavior): `API_KEY_SECRET` and `JWT_SECRET` (if set)
- Bucket secret (default behavior): `PMTILES_BUCKET_SECRET`
- Service accounts (default behavior):
  - `${ORIGIN_SERVICE}-sa@<project>.iam.gserviceaccount.com`
  - `${GATEWAY_SERVICE}-sa@<project>.iam.gserviceaccount.com`

## Optional removals (flags)

- `--delete-bucket-objects`: delete all objects from bucket resolved via `PMTILES_BUCKET_SECRET`
- `--delete-bucket`: delete bucket resolved via `PMTILES_BUCKET_SECRET` (also deletes objects)
- `--delete-artifact-repo`: delete Artifact Registry repo used for gateway images
- `--disable-apis`: disable APIs enabled by deploy script
- `--keep-secrets`: do not delete Secret Manager secrets
- `--keep-service-accounts`: do not delete service accounts

## Examples

Delete services + secrets + SAs, keep bucket objects/repo/APIs:

```bash
./deploy/destroy.sh --env-file ./deploy/env.sh --force
```

Also delete all PMTiles objects from bucket:

```bash
./deploy/destroy.sh --env-file ./deploy/env.sh --force --delete-bucket-objects
```

Full teardown for dedicated project:

```bash
./deploy/destroy.sh \
  --env-file ./deploy/env.sh \
  --force \
  --delete-bucket \
  --delete-artifact-repo \
  --disable-apis
```
