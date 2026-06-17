"""Model for tracking and auditing system dependencies (Packages, APIs, Tools)."""

from enum import Enum
from typing import Any, Dict, Optional
from datetime import datetime, timezone
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, InternalBaseModel


class DependencyStatus(str, Enum):
    NATIVE = "native"      # Bundled with platform
    PENDING = "pending"    # Discovered, needs review
    APPROVED = "approved"  # Reviewed and allowed
    REJECTED = "rejected"  # Blocked from execution


class DependencyCategory(str, Enum):
    PACKAGE = "package"    # PyPI / Python library
    SYSTEM = "system"      # OS Binary (gdal, tippecanoe)
    API = "api"            # Third-party service
    STATIC = "static"      # CDN / Frontend asset


class DependencyRegistry(Base, InternalBaseModel):
    """Registry of all external system dependencies."""

    __tablename__ = "dependency_registry"

    name: Mapped[str] = mapped_column(sa.String, unique=True, index=True, nullable=False)
    category: Mapped[str] = mapped_column(sa.String, index=True, nullable=False)
    status: Mapped[str] = mapped_column(sa.String, index=True, nullable=False)

    license: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)
    citation: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)

    usage_count: Mapped[int] = mapped_column(
        sa.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    first_seen_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=sa.func.now(),
    )
    last_reported_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    version_hint: Mapped[Optional[str]] = mapped_column(sa.String, default=None)

    # Flexible links: {"github": "...", "pypi": "...", "docs": "...", "homepage": "..."}
    links: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)