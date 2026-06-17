# Rotate PMTiles Bucket via Secret Manager

This runbook updates the PMTiles bucket name stored in Secret Manager and rolls the private origin service to use the new bucket.

## Prerequisites

- New bucket already exists and contains your PMTiles data
- You have `gcloud` access to the target project
- `deploy/env.sh` is configured

## 1) Confirm current bucket secret value

```bash
cd /Users/prem/Documents/code_codex/vtiles_cloudrun
source ./deploy/env.sh

gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET"
```

## 2) Rotate bucket value and redeploy origin service

```bash
./deploy/update-bucket.sh --env-file ./deploy/env.sh --bucket <new-bucket-name>
```

This command performs:

- Adds a new version to `PMTILES_BUCKET_SECRET`
- Grants origin service account `storage.objectViewer` on new bucket
- Rolls origin Cloud Run service with new `--bucket=gs://<new-bucket-name>` argument

## 3) Optional: remove old bucket IAM binding

```bash
./deploy/update-bucket.sh --env-file ./deploy/env.sh --bucket <new-bucket-name> --remove-old-binding
```

Use this after confirming traffic is stable on the new bucket.

## 4) Validate deployed origin configuration

```bash
source ./deploy/env.sh

gcloud run services describe "$ORIGIN_SERVICE" \
  --region "$REGION" \
  --format="yaml(spec.template.spec.containers[0].args)"
```

Expected to include:

- `--bucket=gs://<new-bucket-name>`

## 5) Validate tile responses through gateway

```bash
source ./deploy/env.sh

GATEWAY_URL="$(gcloud run services describe "$GATEWAY_SERVICE" --region "$REGION" --format='value(status.url)')"
API_KEY="$(gcloud secrets versions access latest --secret="$API_KEY_SECRET")"

curl -i \
  -H 'Origin: https://example.com' \
  -H "X-API-Key: $API_KEY" \
  "$GATEWAY_URL/<tileset>.json"
```

## Notes

- Gateway redeploy is not required for bucket rotation.
- Changing secret version alone does not switch origin until origin service is rolled.

