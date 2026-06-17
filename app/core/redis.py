import asyncio
import redis.asyncio as aioredis
import redis
from app.core.config import settings
from app.core.logging import logger

_async_redis_client: aioredis.Redis | None = None
_async_client_loop: asyncio.AbstractEventLoop | None = None
_sync_redis_client: redis.Redis | None = None


def get_redis_client(async_mode: bool = True):
    """Returns a Redis client.
    If async_mode=True → returns async Redis client (per-loop singleton).
    If async_mode=False → returns sync Redis client (process singleton).

    Celery workers call asyncio.run() per task, creating and closing a new
    event loop each time. Caching the async client across loops causes
    "Event loop is closed" errors. We detect loop changes and recreate.
    """
    global _async_redis_client, _async_client_loop, _sync_redis_client

    # Add SSL flags if using rediss://
    kwargs = {"decode_responses": True}
    if settings.async_tasks.redis_url.startswith("rediss://"):
        kwargs["ssl_cert_reqs"] = None  # Common for Upstash/managed Redis testing

    if async_mode:
        # Detect stale client: loop changed or loop is closed
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if _async_redis_client is not None and (
            _async_client_loop is not current_loop
            or (_async_client_loop is not None and _async_client_loop.is_closed())
        ):
            _async_redis_client = None
            _async_client_loop = None

        if _async_redis_client is None:
            try:
                _async_redis_client = aioredis.from_url(settings.async_tasks.redis_url, **kwargs)
                _async_client_loop = current_loop
                logger.info("Connected to async Redis client")
            except Exception as e:
                logger.error(f"Async Redis connection failed: {e}")
                raise
        return _async_redis_client
    else:
        if _sync_redis_client is None:
            try:
                _sync_redis_client = redis.from_url(settings.async_tasks.redis_url, **kwargs)
                logger.info("Connected to sync Redis client")
            except Exception as e:
                logger.error(f"Sync Redis connection failed: {e}")
                raise
        return _sync_redis_client


async def close_redis_clients():
    """Close all Redis client connections."""
    global _async_redis_client, _sync_redis_client

    if _async_redis_client:
        try:
            await _async_redis_client.close()
            logger.info("Closed async Redis client")
        except Exception as e:
            logger.error(f"Error closing async Redis client: {e}")
        finally:
            _async_redis_client = None
            _async_client_loop = None

    if _sync_redis_client:
        try:
            _sync_redis_client.close()
            logger.info("Closed sync Redis client")
        except Exception as e:
            logger.error(f"Error closing sync Redis client: {e}")
        finally:
            _sync_redis_client = None

