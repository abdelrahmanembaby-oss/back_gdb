"""Authentication and authorization endpoints for the API.

This module provides endpoints for user registration, login, session management,
and token verification.
"""

import uuid
from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.security import HTTPBearer

from app.core.agents.general_agent import GeneralAgent
from app.core.logging import logger

from app.models.session import Session
from app.models.user import User

from app.schemas.session import (
    SessionResponse,
    AutoNameSessionRequest,
    DeleteSessionResponse,
    SessionExistsResponse,
)

from app.services.database import database_service
from app.api.v1.auth import get_current_user
from app.utils.sanitization import sanitize_string
from app.core.celery.tasks import cleanup_session_storage_task

router = APIRouter()
security = HTTPBearer()
db_service = database_service


async def get_session_by_id(
    session_id: str,
    user: User = Depends(get_current_user),
) -> Session:
    if not session_id:
        raise HTTPException(status_code=400, detail="Session ID is required")

    try:
        session_uuid = UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Session ID format")

    session = await db_service.get_session(str(session_uuid))
    if not session or session.user_id != user.id:
        raise HTTPException(status_code=404, detail="Session not found or not authorized")

    return session


@router.post("", response_model=SessionResponse)
async def create_session(user: User = Depends(get_current_user)):
    session_id = str(uuid.uuid4())
    session_name = "New Session"

    session = await db_service.create_session(
        session_id=session_id,
        user_id=user.id,
        name=session_name,
    )

    return SessionResponse(session_id=session.id, name=session.name)


@router.patch("/{session_id}/name", response_model=SessionResponse)
async def update_session_name(
    session_id: str,
    name: str = Form(...),
    session: Session = Depends(get_session_by_id),
):
    try:
        sanitized_name = sanitize_string(name)
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))

    updated = await db_service.update_session_name(
        str(session.id),
        sanitized_name,
    )

    return SessionResponse(session_id=session.id, name=updated.name)


@router.post("/{session_id}/auto-name", response_model=SessionResponse)
async def auto_name_session(
    session_id: str,
    body: AutoNameSessionRequest,
    session: Session = Depends(get_session_by_id),
):
    try:
        sanitized_prompt = sanitize_string(body.prompt)
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))

    agent = GeneralAgent()
    generated_name = await agent.generate_session_name(
        user_prompt=sanitized_prompt,
        user_id=session.user_id,
        session_id=str(session.id),
    )

    updated = await db_service.update_session_name(
        str(session.id),
        generated_name,
    )

    return SessionResponse(session_id=session.id, name=updated.name)


@router.delete("/{session_id}", response_model=DeleteSessionResponse)
async def delete_session(
    session_id: str,
    session: Session = Depends(get_session_by_id),
):
    from app.core.tool_registry import initialize_executors
    from app.services.tasks.service import task_service

    initialize_executors()
    try:
        await task_service.cancel_active_tasks_for_session(session.id, reason="Session deleted")
    except Exception as e:
        logger.warning(f"Failed to cancel active session tasks for {session.id}: {e}")

    # Soft-delete session row only. Checkpoint cleanup + asset cleanup run async
    # via cleanup_session_storage_task to avoid checkpoint table lock contention
    # from concurrently running (or requeued) agent tasks.
    # Exports are expired synchronously so storage display is correct immediately,
    # even if the Celery worker is down and the async cleanup task never runs.
    async with db_service.get_session_maker() as db_session:
        async with db_session.begin():
            session_row = await db_session.get(Session, session.id)
            if session_row:
                from datetime import datetime, timezone

                session_row.deleted_at = datetime.now(timezone.utc)
                db_session.add(session_row)

        try:
            import sqlalchemy as sa
            from datetime import datetime, timezone
            from app.models.files import Asset

            await db_session.execute(
                sa.update(Asset)
                .where(Asset.session_id == session.id, Asset.deleted_at.is_(None))
                .values(deleted_at=datetime.now(timezone.utc))
            )
            await db_session.commit()
        except Exception as e:
            logger.warning(f"Failed to bulk-stamp asset deleted_at for session {session.id}: {e}")

        try:
            from app.services.exports.service import export_service
            await export_service.expire_session_exports(db_session, session.id)
        except Exception as e:
            logger.warning(f"Failed to synchronously expire exports for session {session.id}: {e}")

    cleanup_session_storage_task.delay(str(session.id))

    # Broadcast real-time updates to all connected tabs for this user
    try:
        from app.events import publish_event, EventEnvelope, EventType
        from app.services.assets.service import asset_service

        # 1. Notify that a session was deleted (for leftbar refresh)
        await publish_event(EventEnvelope(
            event_type=EventType.SESSION_DELETED,
            data={"session_id": str(session.id)},
            user_id=str(session.user_id),
        ))

        # 2. Notify that storage has changed (session cleanup is async, but we want early indicator)
        await asset_service.publish_storage_update(session.user_id)

    except Exception as e:
        logger.warning(f"Failed to publish session-deleted SSE: {e}")

    return DeleteSessionResponse(message=f"Session '{session.id}' deleted successfully.")


@router.get("", response_model=List[SessionResponse])
async def get_user_sessions(user: User = Depends(get_current_user)):
    sessions = await db_service.get_user_sessions(user.id)
    return [
        SessionResponse(
            session_id=s.id,
            name=sanitize_string(s.name),
        )
        for s in sessions
    ]


@router.get("/{session_id}/exists", response_model=SessionExistsResponse)
async def check_session_exists(
    session_id: str,
    user: User = Depends(get_current_user),
):
    try:
        session_uuid = UUID(session_id)
    except ValueError:
        return SessionExistsResponse(
            session_id=uuid.uuid4(),  # placeholder
            exists=False,
            owned=False,
        )

    session = await db_service.get_session(str(session_uuid))

    if not session:
        return SessionExistsResponse(
            session_id=session_uuid,
            exists=False,
            owned=False,
        )

    return SessionExistsResponse(
        session_id=session.id,
        exists=True,
        owned=session.user_id == user.id,
    )
