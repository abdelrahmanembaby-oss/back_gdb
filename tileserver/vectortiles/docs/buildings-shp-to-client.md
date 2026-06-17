# Buildings Shapefile to Cloud Run + MapLibre Client

This runbook takes `buildings.shp` to a live map with basemap context and building overlay.

## 1) Prepare local folders

```bash
cd /Users/prem/Documents/code_codex/vtiles_cloudrun
mkdir -p data/raw dist
```

Place all shapefile sidecar files together under `data/raw/`:

- `buildings.shp`
- `buildings.shx`
- `buildings.dbf`
- `buildings.prj` (recommended)

## 2) Build PMTiles

Use local tools:

```bash
./pipeline/build_pmtiles.sh \
  --input ./data/raw/buildings.shp \
  --output ./dist/buildings.pmtiles \
  --layer buildings \
  --min-zoom 10 \
  --max-zoom 16
```

Or use Dockerized toolchain:

```bash
./pipeline/build_pmtiles_docker.sh \
  --input ./data/raw/buildings.shp \
  --output ./dist/buildings.pmtiles \
  --layer buildings \
  --min-zoom 10 \
  --max-zoom 16
```

Check output:

```bash
ls -lh ./dist/buildings.pmtiles
cat ./dist/buildings.pmtiles.metadata.json | jq .
```

## 3) Configure deployment

```bash
cp ./deploy/env.example ./deploy/env.sh
```

Edit `./deploy/env.sh`:

- `PROJECT_ID="<your-project-id>"`
- `REGION="us-central1"`
- `PMTILES_BUCKET="<private-bucket-name>"` (initial bucket seed value)
- `PMTILES_BUCKET_SECRET="pmtiles-bucket-name"`
- `PUBLIC_TILE_BASE_URL="AUTO"` (or your custom domain)
- `ALLOWED_ORIGINS="https://example.com,http://localhost:8081"`
- `ALLOWED_REFERER_HOSTS="example.com,localhost"`
- `JWT_REQUIRED="false"` (set `true` later when ready)

## 4) Create secrets and deploy Cloud Run

```bash
./deploy/create-secrets.sh ./deploy/env.sh
./deploy/deploy.sh ./deploy/env.sh
```

## 5) Upload buildings PMTiles to private bucket

```bash
source ./deploy/env.sh
BUCKET_NAME="$(gcloud secrets versions access latest --secret="$PMTILES_BUCKET_SECRET")"
./pipeline/upload_pmtiles.sh ./dist/buildings.pmtiles gs://$BUCKET_NAME/buildings.pmtiles
```

## 6) Verify TileJSON from gateway

```bash
source ./deploy/env.sh

GATEWAY_URL="$(gcloud run services describe "$GATEWAY_SERVICE" --region "$REGION" --format='value(status.url)')"
API_KEY="$(gcloud secrets versions access latest --secret="$API_KEY_SECRET")"

curl -i \
  -H 'Origin: http://localhost:8081' \
  -H "X-API-Key: $API_KEY" \
  "$GATEWAY_URL/buildings.json"
```

Expected: HTTP `200` and a JSON response containing `tiles` and `vector_layers`.

## 7) Open the client page with basemap + overlay

```bash
cd ./web/poc
python3 -m http.server 8081
```

Open `http://localhost:8081` and set:

- Tile Service URL: value of `$GATEWAY_URL`
- Tileset Name: `buildings`
- API Key: value of `$API_KEY`
- JWT: leave empty if `JWT_REQUIRED=false`

Click `Load Tiles`.

The page now includes:

- OpenStreetMap raster basemap for context
- Red building polygon overlay from your PMTiles
- Auto-zoom to tileset bounds when available

## 8) Production hardening after validation

- Set `ALLOWED_ORIGINS` to only `https://example.com`
- Set `ALLOWED_REFERER_HOSTS` to only `example.com`
- Enable `JWT_REQUIRED="true"`
- Redeploy:

```bash
./deploy/create-secrets.sh ./deploy/env.sh
./deploy/deploy.sh ./deploy/env.sh
```
