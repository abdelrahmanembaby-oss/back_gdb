# Secure PMTiles on Google Cloud Run

Production-grade reference implementation for serving PMTiles vector tiles from a **private** Google Cloud Storage bucket through a hardened Cloud Run gateway.

## 1. Objectives

- Keep PMTiles objects private in GCS.
- Expose a public tile API for browser clients.
- Enforce authentication and origin restrictions at the public edge.
- Preserve high-performance tile serving using `protomaps/go-pmtiles:v1.22.1`.
- Provide repeatable data pipeline scripts from source vector data (including shapefiles) to PMTiles.
- Make PMTiles bucket selection configurable via Secret Manager.

## 2. Architecture Overview

### 2.1 High-level system diagram

```mermaid
graph TB
  U[MapLibre Client example.com] -->|HTTPS tile requests plus API key and optional JWT| G[Cloud Run Public Gateway]
  G -->|Cloud Run ID token service to service| O[Cloud Run Private Origin go-pmtiles]
  O -->|Private IAM access| B[Google Cloud Storage Private PMTiles Bucket]

  S[Secret Manager] -->|Runtime secret injection| G
  S -->|Bucket-name secret| O
  CI[Data Pipeline local CI or batch] -->|Upload PMTiles| B
```

### 2.2 Trust boundary diagram

```mermaid
graph LR
  subgraph Public Internet
    C[Browser Client]
  end

  subgraph Google Cloud Public Entry
    GW[Public Gateway Service]
  end

  subgraph Google Cloud Private Runtime
    ORG[Private Origin Service]
    GCS[Private PMTiles Bucket]
    SEC[Secret Manager]
  end

  C --> GW
  GW --> ORG
  ORG --> GCS
  SEC --> GW
```

## 3. Why Two Services (Public + Private)

### Problem with exposing `go-pmtiles` directly

If `go-pmtiles` is public and points at a bucket, anyone who discovers the endpoint can request TileJSON and all tile ranges. Browser-only checks are weak without a server-side control point.

### Public gateway responsibilities

- Authenticate every request (`X-API-Key`, optional JWT).
- Restrict use to approved web origins/referers.
- Strip client credentials before upstream forwarding.
- Add security headers and controlled CORS behavior.
- Centralize policy changes without touching origin server.

### Private origin responsibilities

- Serve PMTiles fast using Protomaps server.
- Access private GCS bucket via service account IAM only.
- Stay non-public (`--no-allow-unauthenticated`).

This separation keeps data access private and makes public access policy explicit and auditable.

## 4. Request Flow

```mermaid
sequenceDiagram
  participant Browser as Browser MapLibre
  participant Gateway as Public Gateway Cloud Run
  participant Origin as Private Origin Cloud Run
  participant Bucket as Private GCS Bucket

  Browser->>Gateway: GET buildings.json or z x y.mvt with Origin plus API key plus optional JWT
  Gateway->>Gateway: Validate origin and referer and API key and optional JWT
  Gateway->>Origin: Forward request with Cloud Run ID token
  Origin->>Bucket: Read PMTiles bytes using IAM service account
  Bucket-->>Origin: PMTiles ranges
  Origin-->>Gateway: TileJSON or MVT response
  Gateway-->>Browser: Response with CORS and security headers
```

## 5. Security Controls Implemented

| Layer | Control | What it protects |
|---|---|---|
| Storage | Private bucket with no public object access | Prevents direct PMTiles downloads from GCS |
| Origin service | Cloud Run private ingress (`no-allow-unauthenticated`) | Prevents public invocation of tile origin |
| Service-to-service | Gateway uses ID token to call origin | Prevents non-authorized internal callers |
| Gateway auth | Required `X-API-Key` | Blocks unauthenticated scraping |
| Gateway auth | Optional JWT validation (HS256, aud, iss, exp, nbf) | Enables short-lived user/session authorization |
| Gateway policy | Allowed `Origin` and `Referer` checks | Reduces unauthorized browser embedding |
| Secret handling | Secret Manager injection at runtime (API key, JWT secret, bucket-name secret) | Avoids hard-coded keys and allows controlled bucket rotation |
| Header hygiene | Strip auth headers before proxying to origin | Limits credential propagation |

## 6. Security Justification and Residual Risk

### Failure and attack-path decision flow

```mermaid
flowchart TD
  A[Incoming Request] --> B{Origin or Referer allowed?}
  B -- No --> B1[Reject 403 Forbidden Origin]
  B -- Yes --> C{API key present and valid?}
  C -- No --> C1[Reject 401 Unauthorized Missing or Invalid API key]
  C -- Yes --> D{JWT required?}
  D -- No --> E[Forward to Private Origin]
  D -- Yes --> F{JWT present and valid exp nbf aud iss?}
  F -- No --> F1[Reject 401 Unauthorized Invalid or Expired JWT]
  F -- Yes --> E[Forward to Private Origin]
  E --> G{Origin invocation authorized by IAM ID token?}
  G -- No --> G1[Reject 502 Upstream Auth Failure]
  G -- Yes --> H[Return TileJSON or MVT to Client]
```

### Why this is effective

- Attackers cannot fetch PMTiles directly from GCS because objects are private.
- Attackers cannot invoke origin directly because Cloud Run IAM blocks unauthenticated calls.
- Public endpoint misuse requires bypassing API key validation and browser-origin restrictions.
- If you enable Redis-backed session validation, leaked long-lived static keys become less useful.

### Residual risk to acknowledge

- `Origin` and `Referer` headers are not cryptographic controls outside browsers.
- API keys in browser apps can be extracted by determined users.

### Mitigation strategy

- Prefer Redis-backed session validation when the API already owns session lifecycle.
- Rotate API keys regularly when static-key mode is still enabled.
- Add Cloud Armor rate limiting and WAF policies.

## 7. Data Pipeline Architecture

Input vector data is transformed to PMTiles in repeatable steps:

1. Ingest source data (`.shp`, `.gpkg`, `.geojson`, others supported by GDAL).
2. Normalize geometries with `ogr2ogr` into EPSG:4326.
3. Tile into MBTiles using `tippecanoe` with scale-safe settings.
4. Convert MBTiles to PMTiles using `pmtiles convert`.
5. Upload PMTiles to private GCS bucket.

Scripts:

- `pipeline/build_pmtiles.sh`
- `pipeline/build_pmtiles_docker.sh`
- `pipeline/upload_pmtiles.sh`

## 8. Repository Structure

- `services/gateway/`: Public auth proxy service in Python.
- `deploy/`: Deployment, bucket-rotation, secret, and teardown scripts for Cloud Run.
- `pipeline/`: Data engineering scripts for PMTiles generation.
- `web/poc/`: MapLibre client with OSM basemap and PMTiles overlay.
- `docs/`: Detailed architecture and runbooks.

## 9. Deployment Summary

1. Configure environment file.
2. Create secrets in Secret Manager.
3. Deploy private origin + public gateway services.
4. Upload PMTiles to private bucket.
5. Verify TileJSON and tiles through gateway.

Quick commands:

```bash
cp deploy/env.example deploy/env.sh
./deploy/create-secrets.sh deploy/env.sh
./deploy/deploy.sh deploy/env.sh
source deploy/env.sh
BUCKET_NAME="$(gcloud secrets versions access latest --secret "$PMTILES_BUCKET_SECRET")"
./pipeline/upload_pmtiles.sh ./dist/buildings.pmtiles gs://$BUCKET_NAME/buildings.pmtiles
```

Change bucket later (no gateway redeploy required):

```bash
./deploy/update-bucket.sh --env-file deploy/env.sh --bucket <new-bucket-name>
```

## 10. Client Verification

Serve the POC client and load your tileset:

```bash
cd web/poc
python3 -m http.server 8081
```

Open [http://localhost:8081](http://localhost:8081), then set:

- Tile Service URL: deployed gateway URL
- Tileset Name: e.g. `buildings`
- API Key: secret value from Secret Manager

## 11. Production Hardening Checklist

- Use custom domain and managed TLS for gateway.
- Restrict allowed origins to production domain only.
- Consider enabling Redis-backed short-lived session IDs instead of long-lived static browser keys.
- Rotate secrets on schedule.
- Version PMTiles object names for safe rollback.
- Add observability alerts on 401, 403, 429, and 5xx spikes.

## 12. Detailed Docs

- `docs/deployment.md`
- `docs/architecture.md`
- `docs/data-pipeline.md`
- `docs/buildings-shp-to-client.md`
- `docs/bucket-rotation.md`
- `docs/teardown.md`

## 13. References

- [Protomaps deploy docs for Google Cloud](https://docs.protomaps.com/deploy/google-cloud)
- [Protomaps PMTiles and cloud storage](https://docs.protomaps.com/pmtiles/cloud-storage)
