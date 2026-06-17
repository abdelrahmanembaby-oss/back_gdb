from typing import Optional

from app.core.config import settings
from app.core.logging import logger
from app.core.redis import get_redis_client
from app.constants.async_runtime import ACTIVE_SESSION_KEY_PREFIX, ACTIVE_SESSION_REFRESH_THRESHOLD


def _session_key(session_id: str) -> str:
    return f"{ACTIVE_SESSION_KEY_PREFIX}{session_id}"


async def ensure_active_session(
    session_id: str,
    ttl_seconds: Optional[int] = None,
    refresh_threshold: Optional[float] = None,
) -> None:
    """Ensure the active-session key exists and only refresh when TTL is low."""
    if not session_id:
        return

    ttl_seconds = ttl_seconds or settings.async_tasks.active_session_ttl_seconds
    if ttl_seconds <= 0:
        return

    if refresh_threshold is None:
        refresh_threshold = ACTIVE_SESSION_REFRESH_THRESHOLD

    key = _session_key(session_id)
    redis = get_redis_client(async_mode=True)
    try:
        ttl = await redis.ttl(key)
        refresh_at = int(ttl_seconds * refresh_threshold)
        if ttl in (-2, -1) or ttl < refresh_at:
            await redis.setex(key, ttl_seconds, "1")
    except Exception as e:
        logger.error(f"ActiveSession: Failed to touch {key}: {e}")


async def remove_active_session(session_id: str) -> None:
    """Remove the active-session key for a session."""
    if not session_id:
        return

    key = _session_key(session_id)
    redis = get_redis_client(async_mode=True)
    try:
        await redis.delete(key)
    except Exception as e:
        logger.error(f"ActiveSession: Failed to remove {key}: {e}")
