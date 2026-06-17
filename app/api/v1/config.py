from fastapi import APIRouter
from app.services.config_service import config_service
from app.core.config import settings
from app.constants.formats import serialize_supported_formats, serialize_export_formats

router = APIRouter()

@router.get("/public")
async def get_public_config():
    """Returns safe, public-facing system configurations for the UI."""
    from app.constants.resource_usage import RESOURCE_UNITS
    max_input_chars = await config_service.get_async("quota.max_input_chars")
    max_file_upload_size = await config_service.get_async("quota.max_file_upload_size")
    pricing_rates = await config_service.get_async("billing.pricing_rates")
    
    return {
        "max_input_chars": max_input_chars,
        "max_file_upload_size": max_file_upload_size,
        "supported_formats": serialize_supported_formats(),
        "export_formats": serialize_export_formats(),
        "vector_tile_server": settings.integrations.vector_tile_server_url,
        "raster_tile_server": settings.integrations.raster_tile_server_url,
        "pricing_rates": pricing_rates,
        "resource_units": RESOURCE_UNITS,
        "tile_auth_mode": settings.integrations.tile_auth_mode,
    }
