from app.core.logging import logger
from app.core.redis_pub import publish_to_channel
from .types import EventEnvelope, EventType, STREAM_EVENT_TYPES


async def publish_event(envelope: EventEnvelope) -> None:
    """Publish an EventEnvelope to the owning user's SSE channel."""
    if not envelope.user_id:
        logger.critical(
            "publish_event_missing_user_id",
            event_type=envelope.event_type.value,
            session_id=str(envelope.session_id) if envelope.session_id else None,
            data_task_id=str(envelope.data.get("task_id")) if isinstance(envelope.data, dict) else None,
        )
        return
    await publish_to_channel(f"user:{envelope.user_id}", envelope.to_payload())


__all__ = [
    "EventEnvelope",
    "EventType",
    "STREAM_EVENT_TYPES",
    "publish_event",
]
