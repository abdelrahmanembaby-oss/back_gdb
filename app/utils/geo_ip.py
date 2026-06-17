import httpx
from typing import Optional, Dict
from app.core.logging import logger

async def resolve_ip_location(ip_address: str) -> Optional[Dict[str, str]]:
    """Resolve location data from an IP address using ip-api.com.

    Returns:
        Dict with 'city', 'region', 'country' or None if resolution fails.
    """
    if not ip_address or ip_address in ("127.0.0.1", "localhost", "::1"):
        return {
            "city": "Local",
            "region": "Development",
            "country": "Workspace"
        }

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"http://ip-api.com/json/{ip_address}")
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                return {
                    "city": data.get("city"),
                    "region": data.get("regionName"),
                    "country": data.get("country")
                }

            logger.warning(f"GeoIP: Service returned error status for {ip_address}: {data.get('message')}")
            return None

    except Exception as e:
        logger.error(f"GeoIP: Failed to resolve location for {ip_address}: {e}")
        return None
