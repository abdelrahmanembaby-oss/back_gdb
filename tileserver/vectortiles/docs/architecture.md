# Secure PMTiles on Cloud Run (Google Cloud)

## Problem solved

Serve PMTiles from a private Google Cloud Storage bucket without exposing direct bucket/object access to browsers.

## Architecture

1. **Private origin service (`pmtiles-origin`)**
   - Cloud Run service with image `protomaps/go-pmtiles:v1.22.1`
   - Bucket name resolved from Secret Manager (`PMTILES_BUCKET_SECRET`) during deploy/update
   - Reads from private bucket via service account `roles/storage.objectViewer`
   - Not publicly invokable (`--no-allow-unauthenticated`)

2. **Public gateway service (`pmtiles-gateway`)**
   - Cloud Run service implemented in this repo (`/services/gateway`)
   - Validates:
     - `X-API-Key` (required)
     - Request `Origin`/`Referer` matches `example.com` allow-list
     - Optional HS256 JWT (recommended for stronger control)
   - Proxies to private origin with service-to-service ID token

3. **Private bucket (`gs://<bucket>`)**
   - Stores `.pmtiles`
   - No public object access

4. **Client (`web/poc/index.html`)**
   - MapLibre GL JS
   - Sends API key and optional JWT while requesting TileJSON and vector tiles

## Security model

- Browsers never receive direct signed URLs to GCS objects.
- Origin service is IAM-protected and inaccessible without Cloud Run invoker role.
- Public endpoint still needs valid API key and allowed origin.
- Optional JWT allows short-lived access tokens and server-side revocation control.
- Secrets are stored in Secret Manager (API key, JWT secret, bucket-name secret).

## Notes on "example.com only"

Restricting by `Origin`/`Referer` mitigates casual misuse but is not a cryptographic control (headers can be forged outside browsers).
For production, use **both**:

- API key + origin restriction
- Short-lived JWT issued by your backend for authenticated users
- Optional edge controls (Cloud Armor rate limits/WAF)
