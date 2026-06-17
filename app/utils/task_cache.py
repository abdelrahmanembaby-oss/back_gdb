"""Utility for fast, transient task progress caching in Redis.

Used to avoid Postgres bottlenecks during high-frequency progress updates
while still supporting 'State Recovery' on page refresh.
"""

from app.utils.serialization import json_dumps, json_loads
from typing import Optional, Dict, Any
from datetime import datetime, timezone
from uuid import UUID
from app.core.redis import get_redis_client
from app.core.logging import logger

# Cache duration for transient progress (2 hours is enough for most GIS tasks)
PROGRESS_CACHE_TTL = 7200


def _progress_key(task_id: UUID) -> str:
    return f"task:progress:{task_id}"


def _plan_key(task_id: UUID) -> str:
    return f"task:plan:{task_id}"

async def cache_task_progress(
    task_id: UUID,
    message: Optional[str],
    percent: Optional[float],
    heartbeat: bool = False,
) -> None:
    """Store the latest progress tick in Redis."""
    try:
        redis = get_redis_client(async_mode=True)
        key = _progress_key(task_id)

        # We fetch current to allow partial updates (e.g. update message without percent)
        raw = await redis.get(key)
        data = json_loads(raw) if raw else {}

        if message is not None:
            data["message"] = message
        if percent is not None:
            data["percent"] = percent
        if heartbeat:
            data["heartbeat_at"] = datetime.now(timezone.utc).isoformat()

        await redis.setex(key, PROGRESS_CACHE_TTL, json_dumps(data))
    except Exception as e:
        logger.error(f"TaskCache: Failed to cache progress for {task_id}: {e}")

async def get_cached_task_progress(task_id: UUID) -> Dict[str, Any]:
    """Retrieve the latest progress tick from Redis."""
    try:
        redis = get_redis_client(async_mode=True)
        key = _progress_key(task_id)
        raw = await redis.get(key)
        return json_loads(raw) if raw else {}
    except Exception:
        return {}


async def cache_task_plan(task_id: UUID, plan: Dict[str, Any]) -> None:
    """Store UI task-plan metadata for refresh recovery."""
    try:
        redis = get_redis_client(async_mode=True)
        key = _plan_key(task_id)
        await redis.setex(key, PROGRESS_CACHE_TTL, json_dumps(plan or {}))
    except Exception as e:
        logger.error(f"TaskCache: Failed to cache plan for {task_id}: {e}")


async def get_cached_task_plan(task_id: UUID) -> Dict[str, Any]:
    """Retrieve cached UI task-plan metadata."""
    try:
        redis = get_redis_client(async_mode=True)
        raw = await redis.get(_plan_key(task_id))
        data = json_loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def clear_cached_task_state(task_id: UUID) -> None:
    """Delete transient Redis state for a task after it reaches a terminal status."""
    try:
        redis = get_redis_client(async_mode=True)
        await redis.delete(_progress_key(task_id), _plan_key(task_id))
    except Exception as e:
        logger.error(f"TaskCache: Failed to clear cached state for {task_id}: {e}")
