# PMTiles Auth Gateway

Public Cloud Run service that authenticates requests and proxies them to a private `go-pmtiles` origin.
The gateway is implemented in Python and shares its auth helpers with the raster tile gateway.

## Environment variables

- `ORIGIN_BASE_URL` (required): private Cloud Run origin URL
- `ORIGIN_REQUIRE_ID_TOKEN`: `true|false` (default `true`)
- `ORIGIN_AUDIENCE` (optional): defaults to `ORIGIN_BASE_URL`
- `API_KEYS_CSV`: comma-separated API keys when `USE_REDIS_KEYS=false`
- `USE_REDIS_KEYS`: `true|false`
- `REDIS_URL`: optional full Redis URL
- `REDIS_HOST`: required when `USE_REDIS_KEYS=true` and `REDIS_URL` is not set
- `REDIS_PORT`: defaults to `6379`
- `REDIS_DB`: defaults to `0`
- `REDIS_AUTH_STRING`: optional Redis auth token
- `REDIS_KEY_PREFIX`: defaults to `active-session:`
- `REDIS_LOOKUP_TIMEOUT_SECONDS`: defaults to `2`
- `ALLOWED_ORIGINS` (required): comma-separated origins, e.g. `https://example.com`
- `ALLOWED_REFERER_HOSTS` (optional): comma-separated hosts, e.g. `example.com`
- `ALLOW_API_KEY_QUERY`: `true|false` (default `true`)
- `API_KEY_HEADER`: defaults to `x-api-key`

## Endpoints

- `GET /healthz`
- `GET /<tileset>.json`
- `GET /<tileset>/<z>/<x>/<y>.mvt`
