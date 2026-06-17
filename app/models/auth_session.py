"""This file contains the model for tracking authenticated user sessions."""

from typing import TYPE_CHECKING
from datetime import datetime, timezone
from uuid import UUID
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB, UUID
from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.user import User


class UserAuthSession(Base, BaseModel):
    """Model for tracking active user login sessions.

    Attributes:
        id: Session ID (UUIDv7 PK).
        user_id: The user this session belongs to (UUIDv7 FK).
        details: JSON metadata about the session (IP, Browser, Location).
        is_revoked: Whether the session has been manually killed.
        last_active_at: Last time this session made a request.
        expires_at: When the session naturally expires.
    """

    __tablename__ = "user_auth_session"

    user_id: Mapped[UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
    is_revoked: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    last_active_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))

    user: Mapped["User"] = relationship(back_populates="auth_sessions")
