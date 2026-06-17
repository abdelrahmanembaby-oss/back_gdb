"""Base models and common imports for all models."""

from datetime import datetime, timezone
from typing import Annotated, Optional
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.dialects.postgresql import UUID
import uuid6


class Base(DeclarativeBase):
    """Base class for all models."""
    
    def model_dump(self) -> dict:
        """Convert SQLAlchemy model to dictionary."""
        return {c.key: getattr(self, c.key) for c in self.__table__.columns}



# Reusable types for common fields
timestamp = Annotated[
    datetime, 
    mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False
    )
]

updated_timestamp = Annotated[
    datetime, 
    mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
        nullable=False
    )
]


class BaseModel:
    """Base mixin for EXTERNAL entities.
    Uses UUIDv7 for sequential, time-ordered, and globally unique primary keys.
    """
    id: Mapped[sa.UUID] = mapped_column(
        UUID(as_uuid=True), 
        primary_key=True, 
        default=uuid6.uuid7
    )
    
    created_at: Mapped[timestamp] = mapped_column(default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[updated_timestamp] = mapped_column(default=lambda: datetime.now(timezone.utc))


class SoftDeleteMixin:
    """Mixin to provide soft-delete capabilities to a model."""
    deleted_at: Mapped[Optional[datetime]] = mapped_column(
        sa.DateTime(timezone=True), nullable=True, default=None
    )

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class InternalBaseModel:
    """Base mixin for INTERNAL entities.
    Uses standard Auto-incrementing Integers for maximum performance in joins.
    """
    id: Mapped[int] = mapped_column(
        sa.Integer, 
        primary_key=True, 
        autoincrement=True
    )
    
    created_at: Mapped[timestamp] = mapped_column(default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[updated_timestamp] = mapped_column(default=lambda: datetime.now(timezone.utc))
