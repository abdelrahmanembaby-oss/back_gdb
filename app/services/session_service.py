from typing import Optional
from datetime import datetime, timezone
from uuid import UUID
from sqlalchemy import select, delete, or_
from app.models.auth_session import UserAuthSession
from app.services.database import database_service
from app.core.logging import logger
from fastapi import HTTPException
from app.services.active_session_tracker import remove_active_session

class SessionService:
    """Service for managing user authentication sessions and enforcement rules."""

    async def revoke_session(self, session_id: str, user_id: UUID) -> bool:
        """Revoke a specific session for a user."""
        async with database_service.get_session_maker() as db:
            stmt = select(UserAuthSession).where(
                UserAuthSession.id == UUID(session_id),
                UserAuthSession.user_id == user_id
            )
            result = await db.execute(stmt)
            session = result.scalars().first()
            if session:
                session.is_revoked = True
                db.add(session)
                await db.commit()
                await remove_active_session(session_id)
                return True
            return False

    async def validate_session_constraints(
        self,
        user_id: UUID,
        new_location: Optional[dict]
    ):
        """Monitor session constraints (currently no-op)."""
        return


    async def cleanup_expired_sessions(self) -> int:
        """Purge sessions that are revoked or expired.

        Returns:
            Number of sessions deleted.
        """
        async with database_service.get_session_maker() as db:
            now = datetime.now(timezone.utc)
            stmt = delete(UserAuthSession).where(
                or_(
                    UserAuthSession.is_revoked == True,
                    UserAuthSession.expires_at < now
                )
            )
            result = await db.execute(stmt)
            await db.commit()
            count = result.rowcount
            if count > 0:
                logger.info(f"AuthGuard: Purged {count} expired/revoked sessions.")
            return count

session_service = SessionService()
