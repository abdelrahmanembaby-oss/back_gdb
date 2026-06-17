"""Config Service - Dynamic system settings management."""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from app.services.database import database_service
from app.models.system_config import SystemConfig
from app.core.config import settings
from app.core.rate_limits import RATE_LIMIT_AUTH_DEFAULT, RATE_LIMIT_CHAT_DEFAULT, RATE_LIMIT_DEFAULT

logger = logging.getLogger(__name__)

class ConfigService:
    _cache: Dict[str, Tuple[Any, float]] = {}
    _CACHE_TTL = 60.0  # seconds — quota config changes rarely, 60s staleness is fine

    def get(self, key: str, default: Any = None) -> Any:
        """Get a setting by key (Synchronous).

        Sync consumers like SlowAPI cannot await a DB lookup, so this path only
        reads the in-memory snapshot populated by startup warmup / admin updates.
        """
        entry = self._cache.get(key)
        if entry and time.monotonic() < entry[1]:
            return entry[0]
        return self._get_hardcoded_fallback(key, default)

    async def get_async(self, key: str, default: Any = None) -> Any:
        """Asynchronous getter for config values - in-memory cache → DB → hardcoded fallback."""
        # 1. In-memory cache (avoids DB round-trip for hot config keys like quota.storage_gb)
        entry = self._cache.get(key)
        if entry and time.monotonic() < entry[1]:
            return entry[0]

        # 2. Try DB
        try:
            async with database_service.get_session_maker() as session:
                stmt = select(SystemConfig).where(SystemConfig.key == key)
                result = await session.execute(stmt)
                config = result.scalars().first()

                if config:
                    self._cache[key] = (config.value, time.monotonic() + self._CACHE_TTL)
                    return config.value
        except Exception as e:
            logger.warning(f"Config DB Read Error for {key}: {e}")

        # 3. Fallback to hardcoded settings
        return self._get_hardcoded_fallback(key, default)

    async def set_async(self, key: str, value: Any, category: str = "general", description: str = "") -> None:
        """Set or update a configuration value."""
        async with database_service.get_session_maker() as session:
            stmt = select(SystemConfig).where(SystemConfig.key == key)
            result = await session.execute(stmt)
            config = result.scalars().first()

            if config:
                config.value = value
                if description:
                    config.description = description
            else:
                config = SystemConfig(
                    key=key,
                    value=value,
                    category=category,
                    description=description
                )

            session.add(config)
            await session.commit()

        self._cache[key] = (value, time.monotonic() + self._CACHE_TTL)
        logger.info(f"Config Updated (DB Only): {key} = {value}")

    async def warm_cache(self, keys: Optional[List[str]] = None) -> None:
        """Preload config values into the in-memory cache for sync readers."""
        try:
            async with database_service.get_session_maker() as session:
                stmt = select(SystemConfig)
                if keys:
                    stmt = stmt.where(SystemConfig.key.in_(keys))
                result = await session.execute(stmt)
                configs = list(result.scalars().all())

            expiry = time.monotonic() + self._CACHE_TTL
            for config in configs:
                self._cache[config.key] = (config.value, expiry)
            logger.info(f"Config cache warmed with {len(configs)} entries")
        except Exception as e:
            logger.warning(f"Config cache warm failed: {e}")

    async def list_configs(self, category: Optional[str] = None) -> List[SystemConfig]:
        """List all configurations, optionally filtered by category."""
        async with database_service.get_session_maker() as session:
            stmt = select(SystemConfig)
            if category:
                stmt = stmt.where(SystemConfig.category == category)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    def _get_hardcoded_fallback(self, key: str, default: Any) -> Any:
        """Maps DB keys to internal safe defaults."""
        logger.debug(f"ConfigService: [Fallback] Key '{key}' not in database, using hardcoded defaults.")
        mapping = {
            "quota.storage_gb": 50,             # Internal safe default
            "quota.max_file_upload_size": 5,    # Max file size in GB
            "quota.max_input_chars": 16000,     # Internal safe default
            "quota.max_agent_iterations": 35,   # Max loops the agent can perform
            "ai.max_context_messages": 30,
            "ai.default_model": "openai:gpt-5.2",
            "rate_limit.auth": [RATE_LIMIT_AUTH_DEFAULT],
            "rate_limit.chat": [RATE_LIMIT_CHAT_DEFAULT],
            "rate_limit.default": [RATE_LIMIT_DEFAULT],
            "billing.pricing_rates": {
                "MAPBOX_TILE": 0.00025,
                "VECTOR_TILE": 0.00010,
                "RASTER_TILE": 0.00050,
                "VECTOR_TILE_GATEWAY": 0.00020,
                "RASTER_TILE_GATEWAY": 0.00080,
                "GCS_STORAGE_GB_MONTH": 0.366836
            },
            "billing.infra_components": {
                "VM": 45.00,
                "CLOUDSQL": 198.946,
                "REDIS": 35.77,
                "artifact_registry_repository":5.522177,


                # Cloud Run services
                "CLOUD_RUN_API": 39.42,
                "CLOUD_RUN_WEB": 13.14,
                "CLOUD_RUN_FLOWER": 13.14,

                # Worker pools (✅ separate!)
                "WORKER_POOL_LIGHT": 131.17925,
                "WORKER_POOL_HEAVY": 72.08079,
                "WORKER_POOL_BEAT": 32.794812,


                }
        }
        return mapping.get(key, default)

# Singleton instance
config_service = ConfigService()
