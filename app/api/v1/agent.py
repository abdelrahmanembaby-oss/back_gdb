"""Chatbot API endpoints for handling chat interactions.

This module provides endpoints for chat interactions, including regular chat,
streaming chat, message history management, and chat history clearing.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Header, BackgroundTasks
from uuid import UUID
from app.api.v1.session import get_session_by_id
from app.core.config import CHECKPOINT_TABLES, settings
from app.core.limiter import limiter, get_dynamic_chat_limit, get_dynamic_default_limit
from app.core.logging import logger
from app.models.session import Session
from app.services.database import database_service
from app.schemas.agent import (
    ChatResponse,
    ChatRequest,
    AgentContext,
    TaskUpdateRequest,
    TaskUpdateResponse,
    StreamResponse,
    AbortStreamResponse,
    ClearChatHistoryResponse,
)
from langchain_core.messages import HumanMessage
from app.events import publish_event, EventEnvelope, EventType
from app.core.redis import get_redis_client
from sqlalchemy import delete, table, column
from app.services.agent_service import get_agent, get_session_files_from_db
from app.services.tasks.service import task_service
from app.utils import process_messages
from app.utils.auth import verify_internal_task_update_token

router = APIRouter()
agent = get_agent()


@router.post("/run", response_model=ChatResponse)
@limiter.limit(get_dynamic_chat_limit)
async def run(
    request: Request,
    chat_request: ChatRequest,
    session: Session = Depends(get_session_by_id),
):
    """Handle a chat request using LangGraph."""
    try:
        # Character length validation
        from app.services.config_service import config_service

        max_input_chars = await config_service.get_async("quota.max_input_chars")

        if len(chat_request.query) > max_input_chars:
            raise HTTPException(
                status_code=400, detail=f"Prompt too long. Maximum allowed length is {max_input_chars} characters."
            )

        logger.info(
            "chat_request_received",
            session_id=str(session.id),
            message=chat_request.query,
        )

        files = await get_session_files_from_db(str(session.id))

        message = HumanMessage(
            content=chat_request.query,
            additional_kwargs={"created_at": datetime.now(timezone.utc).isoformat()},
        )

        context = AgentContext(
            files=files,
            session_id=session.id,
            user_id=session.user_id,
            selected_provider=chat_request.provider,
        )

        result = await agent.get_response(message, context)

        logger.info("chat_request_processed", session_id=str(session.id))
        return ChatResponse(messages=process_messages(result))

    except Exception as e:
        logger.error("chat_request_failed", session_id=str(session.id), error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error occurred during chat processing") from e


import asyncio

@router.post("/stream", response_model=StreamResponse)
@limiter.limit(get_dynamic_chat_limit)
async def stream(
    request: Request,
    chat_request: ChatRequest,
    bg_tasks: BackgroundTasks,
    session: Session = Depends(get_session_by_id),
):
    """Trigger an agent run — all events are delivered via the SSE global bus."""
    redis_client = get_redis_client(True)
    session_id_str = str(session.id)
    user_id_str = str(session.user_id) if session.user_id else None

    # Character length validation
    from app.services.config_service import config_service
    max_input_chars = await config_service.get_async("quota.max_input_chars")

    if len(chat_request.query) > max_input_chars:
        raise HTTPException(
            status_code=400, detail=f"Prompt too long. Maximum allowed length is {max_input_chars} characters."
        )

    await redis_client.delete(f"session:{session_id_str}:abort")
    files = await get_session_files_from_db(session_id_str)

    message = HumanMessage(
        content=chat_request.query,
        additional_kwargs={"created_at": datetime.now(timezone.utc).isoformat()},
    )

    context = AgentContext(
        files=files,
        session_id=session.id,
        user_id=session.user_id,
        selected_provider=chat_request.provider,
    )

    async def run_agent() -> None:
        """Run the agent and publish all events to the SSE bus."""
        try:
            async for event in agent.get_stream_response(message, context):
                stop_signal = await redis_client.get(f"session:{session_id_str}:abort")
                if stop_signal:
                    await publish_event(EventEnvelope(
                        event_type=EventType.STREAM_ABORTED,
                        session_id=session_id_str,
                        user_id=user_id_str,
                    ))
                    logger.info(f"Stream aborted for session {session_id_str}")
                    break
                await publish_event(event)
        except Exception as e:
            logger.error("stream_generator_failed", session_id=session_id_str, error=str(e))
            await publish_event(EventEnvelope(
                event_type=EventType.ERROR,
                session_id=session_id_str,
                user_id=user_id_str,
                data={"message": "An error occurred during streaming."},
            ))
        finally:
            await asyncio.sleep(0.5)
            await publish_event(EventEnvelope(
                event_type=EventType.END,
                session_id=session_id_str,
                user_id=user_id_str,
            ))

    bg_tasks.add_task(run_agent)
    return StreamResponse()


@router.post("/stream/abort", response_model=AbortStreamResponse)
@limiter.limit(get_dynamic_default_limit)
async def abort_stream(request: Request, session: Session = Depends(get_session_by_id)):
    """Signal an ongoing stream to stop by setting a Redis flag."""
    try:
        redis_client = get_redis_client(True)
        await redis_client.set(f"session:{str(session.id)}:abort", "1", ex=60)
        return AbortStreamResponse(message="Abort signal sent")
    except Exception as e:
        logger.error("stream_abort_failed", error=str(e))
        raise HTTPException(status_code=500, detail="Internal server error occurred while aborting stream") from e


@router.post("/task-update", response_model=TaskUpdateResponse)
async def task_update(
    chat_request: TaskUpdateRequest,
    request: Request,
    bg_tasks: BackgroundTasks,
    internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
):
    """Handle a task update and stream agent events to the frontend in real time."""
    try:
        verify_internal_task_update_token(internal_token)
    except ValueError as e:
        raise HTTPException(status_code=403, detail="Forbidden") from e

    logger.info("task_update_endpoint_called", extra={"task_id": chat_request.task_id})

    task_result = chat_request.result
    raw_task_id = chat_request.task_id or task_result.task_id or task_result.external_id
    if raw_task_id is None:
        return TaskUpdateResponse(status="error", detail="task_id is required")

    try:
        try:
            task_uuid = UUID(str(raw_task_id))
            task = await database_service.get_task(task_uuid)
        except ValueError:
            task = await database_service.get_task_by_external_id(str(raw_task_id))

        if not task:
            logger.error("task_update_task_not_found", task_id=raw_task_id)
            return TaskUpdateResponse(status="error", detail="Task not found")

        bg_tasks.add_task(
            task_service.finalize_task,
            task_id=task.id,
            status=task_result.status,
            result=task_result,
            display_message=task_result.message,
        )

        return TaskUpdateResponse(status="ok")

    except Exception as e:
        logger.error("task_update_endpoint_failed", exc_info=True)
        return TaskUpdateResponse(status="error", detail=str(e))


@router.get("/messages", response_model=ChatResponse)
async def get_session_messages(
    request: Request,
    session: Session = Depends(get_session_by_id),
):
    """Get all messages for a session."""
    try:
        state = await agent._get_graph_state(str(session.id))
        messages = state.values.get("messages", []) if state and state.values else []

        return ChatResponse(messages=process_messages(messages))

    except Exception as e:
        logger.error("get_messages_failed", session_id=str(session.id), error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error occurred while retrieving messages") from e


@router.delete("/messages", response_model=ClearChatHistoryResponse)
async def clear_chat_history(
    request: Request,
    session: Session = Depends(get_session_by_id),
):
    """Clear all messages for a session."""
    try:
        session_id_str = str(session.id)
        async with database_service.get_session_maker() as db_session:
            async with db_session.begin():
                for table_name in CHECKPOINT_TABLES:
                    try:
                        stmt = delete(table(table_name)).where(column("thread_id") == session_id_str)
                        await db_session.execute(stmt)
                        logger.info(f"Cleared {table_name} for session {session_id_str}")
                    except Exception as e:
                        logger.error(f"Error clearing {table_name}", error=str(e))
                        raise

        try:
            await agent.delete_thread(session_id_str)
        except Exception as e:
            logger.warning("chat_history_clear_delete_thread_failed", session_id=session_id_str, error=str(e))

        logger.info("chat_history_cleared", session_id=session_id_str)
        return ClearChatHistoryResponse(message="Chat history cleared successfully")
    except Exception as e:
        logger.error(
            "clear_chat_history_failed",
            session_id=str(session.id),
            error=str(e),
            exc_info=True,
        )
        raise HTTPException(
            status_code=500, detail="Internal server error occurred while clearing chat history"
        ) from e
