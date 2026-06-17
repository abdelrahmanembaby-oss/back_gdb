"""Model for per-event dependency usage/install audit logs."""

from typing import Optional
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.postgresql import UUID

from app.models.base import Base, InternalBaseModel


class DependencyUsageLog(Base, InternalBaseModel):
    """One row per dependency usage / install / block event."""

    __tablename__ = "dependency_usage_log"

    dependency_id: Mapped[int] = mapped_column(
        sa.ForeignKey("dependency_registry.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    dependency_name_snapshot: Mapped[str] = mapped_column(
        sa.String,
        index=True,
        nullable=False,
    )

    action: Mapped[str] = mapped_column(
        sa.String,
        index=True,
        nullable=False,
    )
    # Suggested values:
    # - already_present
    # - install_success
    # - install_failed
    # - blocked_rejected

    purpose: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    prompt_excerpt: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    version_hint: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)
    blocked_reason: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)

    user_id: Mapped[Optional[UUID]] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("user.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )

    session_id: Mapped[Optional[UUID]] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("session.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )