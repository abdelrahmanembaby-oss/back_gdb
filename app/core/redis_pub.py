import time
from typing import Any

from app.core.redis import get_redis_client
from app.core.logging import logger
from app.constants.async_runtime import SSE_STREAM_RETENTION_SECONDS
from app.utils.serialization import json_dumps


async def publish_to_channel(channel: str, data: Any):
    """Publishes data to a Redis Stream for a specific user.
    Pure Redis Streams implementation: Eliminates redundant Pub/Sub.
    """
    if not channel.startswith("user:"):
        # We only handle user-specific streams for SSE
        return

    user_id = channel.split("user:", 1)[1]
    stream_key = f"sse:stream:user:{user_id}"
    payload = json_dumps(data)

    redis_client = get_redis_client(async_mode=True)
    stream_retention_seconds = SSE_STREAM_RETENTION_SECONDS

    try:
        # 1. Add to Stream (The single source of truth)
        # We use '*' to let Redis generate the ID (timestamp-sequence)
        await redis_client.xadd(stream_key, {"payload": payload})

        # 2. Trim old events to prevent memory bloat
        cutoff_ms = int((time.time() - stream_retention_seconds) * 1000)
        await redis_client.xtrim(stream_key, minid=f"{cutoff_ms}-0", approximate=True)
        
    except Exception as e:
        logger.error(f"Failed to publish to Redis Stream {stream_key}: {e}")
