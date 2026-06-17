"""This file contains the session model for the application."""

from typing import TYPE_CHECKING, List

from sqlalchemy import String, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID

from app.models.base import Base, BaseModel, SoftDeleteMixin

if TYPE_CHECKING:
    from app.models.task import Task
    from app.models.user import User
    from app.models.files import Asset


class Session(Base, BaseModel, SoftDeleteMixin):
    """Session model for storing chat sessions.

    Attributes:
        id: The primary key (UUIDv7)
        user_id: Foreign key to the user (UUIDv7)
        name: Name of the session (defaults to empty string)
        created_at: When the session was created
        user: Relationship to the session owner
    """

    __tablename__ = "session"
    __table_args__ = (Index("idx_session_user_id", "user_id"),)

    user_id: Mapped[UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String, default="New Session", nullable=False)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="sessions")
    tasks: Mapped[List["Task"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    assets: Mapped[List["Asset"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
