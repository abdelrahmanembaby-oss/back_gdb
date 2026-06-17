PROJECT_ID="assetrx-slr"
REGION="us-east1"

# Initial/private bucket seed value (used to create secret version if needed).
# You can later rotate bucket by adding a new version to PMTILES_BUCKET_SECRET.
PMTILES_BUCKET="griidai-assets"

# Public URL where browser clients call tiles.
# Use "AUTO" to use the gateway run.app URL; set your custom domain for production.
PUBLIC_TILE_BASE_URL="https://devvtiles.griidai.com"

# Cloud Run service names.
ORIGIN_SERVICE="pmtiles-origin"
GATEWAY_SERVICE="pmtiles-gateway"

# Artifact Registry for gateway image.
AR_REPO="tiles"
GATEWAY_IMAGE=""

# Security controls.
ALLOWED_ORIGINS="https://dev.griidai.com,http://localhost:5173"
ALLOWED_REFERER_HOSTS="dev.griidai.com,localhost"
USE_REDIS_KEYS="false"
REDIS_URL=""
REDIS_HOST=""
REDIS_PORT="6379"
REDIS_AUTH_STRING=""
REDIS_DB="0"
REDIS_KEY_PREFIX="active-session:"
REDIS_LOOKUP_TIMEOUT_SECONDS="2"

# Secret Manager secret names (not values).
API_KEYS_SECRET="tiles-api-keys"    
PMTILES_BUCKET_SECRET="pmtiles-bucket-name"

# Runtime tuning.
ORIGIN_CACHE_SIZE_MB="500"
GATEWAY_MIN_INSTANCES="0"
GATEWAY_MAX_INSTANCES="20"
ORIGIN_MAX_INSTANCES="5"


# export API_KEYS_VALUE="9e5691fce3fa4c2692f59f1fe50540b234a00f665885db3f,543a8f1880e417f3790f020b4fa96b7b6ce1b4b17e514068,ef70fd813924fef8b5c8a0d2ea42213c7b3b0beac8cd7bd5"
# Created version [1] of the secret [tiles-api-keys].
# Created new version for secret: tiles-api-keys
# API keys value (store securely): 9e5691fce3fa4c2692f59f1fe50540b234a00f665885db3f,543a8f1880e417f3790f020b4fa96b7b6ce1b4b17e514068,ef70fd813924fef8b5c8a0d2ea42213c7b3b0beac8cd7bd5
# Created version [3] of the secret [pmtiles-bucket-name].
# Created new version for secret: pmtiles-bucket-name
