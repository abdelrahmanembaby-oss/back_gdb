from typing import Optional

from psycopg_pool import AsyncConnectionPool

from app.core.config import settings
from app.core.logging import logger

_pool: Optional[AsyncConnectionPool] = None


def _normalize_psycopg_dsn(url: str) -> str:
    if not url:
        return url
    if "+asyncpg" in url:
        return url.replace("+asyncpg", "")
    if "+psycopg2" in url:
        return url.replace("+psycopg2", "")
    if "+psycopg" in url:
        return url.replace("+psycopg", "")
    return url


async def get_async_pg_pool() -> Optional[AsyncConnectionPool]:
    global _pool
    if _pool is not None and _pool.closed:
        _pool = None
    if _pool is None:
        try:
            max_size = settings.database.postgres_pool_size
            dsn = _normalize_psycopg_dsn(settings.database.postgres_url)
            _pool = AsyncConnectionPool(
                dsn,
                open=False,
                max_size=max_size,
                reconnect_timeout=30,
                max_lifetime=1800,
                max_idle=300,
                check=AsyncConnectionPool.check_connection,
                kwargs={
                    "autocommit": True,
                    "connect_timeout": 5,
                    "prepare_threshold": 0,
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 5,
                },
            )
            await _pool.open()
            logger.info(
                "psycopg_pool_created",
                max_size=max_size,
                environment=settings.ENVIRONMENT.value,
            )
        except Exception as e:
            logger.error(
                "psycopg_pool_creation_failed",
                error=str(e),
                environment=settings.ENVIRONMENT.value,
            )
            if settings.is_production_like:
                logger.warning("continuing_without_psycopg_pool", environment=settings.ENVIRONMENT.value)
                return None
            raise
    return _pool


async def close_async_pg_pool() -> None:
    global _pool
    if _pool is None:
        return
    await _pool.close()
    _pool = None


async def invalidate_async_pg_pool() -> None:
    """Force-close and clear the shared psycopg pool so it is recreated cleanly."""
    global _pool

    if _pool is None:
        return

    try:
        await _pool.close()
    except Exception as e:
        logger.warning(
            "psycopg_pool_invalidation_close_failed",
            error=str(e),
            environment=settings.ENVIRONMENT.value,
        )
    finally:
        _pool = None
        logger.info("psycopg_pool_invalidated", environment=settings.ENVIRONMENT.value)
