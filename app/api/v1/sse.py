import asyncio
import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.core.redis import get_redis_client
from app.core.logging import logger
from app.events.types import EventEnvelope, EventType
from app.utils.serialization import json_dumps, json_loads
from app.utils.auth import verify_token
from app.services.database import database_service
from app.core.config import settings

router = APIRouter()

@router.get("")
async def sse_connection(
    request: Request,
    token: str,
):
    """Establish an SSE connection for a user.
    Uses Pure Redis Streams (XREAD) to handle both live and historical events.
    """
    redis_client = get_redis_client(async_mode=True)

    # 1. Authenticate the connection
    user_id_str, _ = verify_token(token)
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Unauthorized")

    user = await database_service.get_user(UUID(user_id_str))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    def format_sse(payload: dict, event_id: str | None) -> str:
        message = ""
        if event_id:
            message += f"id: {event_id}\n"
        message += f"data: {json_dumps(payload)}\n\n"
        return message

    async def event_generator():
        # Use the browser-standard Last-Event-ID header as the canonical resume cursor.
        # The query-param fallback exists only for non-browser/manual clients.
        last_id = (
            request.headers.get("last-event-id")
            or request.headers.get("Last-Event-ID")
            or request.query_params.get("last_id")
            or "$"
        )
        stream_key = f"sse:stream:user:{user_id_str}"
        
        # Notify the client that we are connected
        yield format_sse(EventEnvelope(event_type=EventType.CONNECTED).to_payload(), None)

        # Heartbeat settings
        heartbeat_interval = 15.0
        last_heartbeat = time.time()

        try:
            while True:
                # 1. Blocking Read from Redis Stream
                # Use 'XREAD BLOCK 1000' to wait up to 1s for new messages
                # This is extremely efficient and solves the "missed message" race condition
                try:
                    # If last_id is "$", it only reads NEW messages after the connection starts.
                    # If last_id is a real timestamp, it reads everything AFTER that point.
                    streams = await redis_client.xread(
                        {stream_key: last_id}, 
                        count=10, 
                        block=1000
                    )

                    if streams:
                        # Format: [[stream_name, [(event_id, {fields})]]]
                        for _, messages in streams:
                            for event_id, fields in messages:
                                last_id = event_id  # Update cursor
                                payload_raw = fields.get("payload")
                                if payload_raw:
                                    try:
                                        payload = json_loads(payload_raw)
                                        yield format_sse(payload, event_id)
                                    except Exception:
                                        continue

                    # 2. Check for Disconnection
                    if await request.is_disconnected():
                        logger.info(f"SSE client disconnected: user {user_id_str}")
                        break

                    # 3. Heartbeat (Keep-Alive)
                    now = time.time()
                    if now - last_heartbeat >= heartbeat_interval:
                        yield ": keep-alive\n\n"
                        last_heartbeat = now

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"SSE: Stream error for {user_id_str}: {e}")
                    # Brief pause before retrying the loop to prevent rapid-fire log errors
                    await asyncio.sleep(2)
                    
        except Exception as outer_e:
            logger.error(f"SSE: Fatal stream error for {user_id_str}: {outer_e}")
        finally:
            logger.info(f"SSE loop closed for user {user_id_str}")

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
