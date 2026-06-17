
from enum import Enum

class ResourceUsageType(str, Enum):
    MAPBOX_TILE = "MAPBOX_TILE"
    VECTOR_TILE = "VECTOR_TILE"
    RASTER_TILE = "RASTER_TILE"
    VECTOR_TILE_GATEWAY = "VECTOR_TILE_GATEWAY"
    RASTER_TILE_GATEWAY = "RASTER_TILE_GATEWAY"
    GCS_STORAGE_GB_MONTH = "GCS_STORAGE_GB_MONTH"
    NETWORK_EGRESS_MB = "NETWORK_EGRESS_MB"
    REDIS_MONTHLY = "REDIS_MONTHLY"
# Human-readable unit labels for billing and reporting
RESOURCE_UNITS = {
    "MAPBOX_TILE": "per 1,000 tiles",
    "VECTOR_TILE": "per 1,000 tiles",
    "RASTER_TILE": "per 1,000 tiles",
    "GCS_STORAGE_GB_MONTH": "per GB / month",
    "VM_MONTHLY": "per month (Total)",
    "CLOUDSQL_MONTHLY": "per month (Total)",
    "NETWORK_EGRESS_MB": "per MB"
}