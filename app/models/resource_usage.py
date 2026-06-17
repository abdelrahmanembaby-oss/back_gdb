from typing import Any, Dict, Optional
from uuid import UUID
from datetime import date
from sqlalchemy import ForeignKey, String, Integer, Date, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID

from app.models.base import Base, BaseModel


class ResourceUsage(Base, BaseModel):
    """Tracks resource consumption for cost attribution and usage tracing.
    
    This model is designed for atomic increments (upserts) to keep the 
    database size lean while providing high-resolution tracing.
    """

    __tablename__ = "resource_usage"

    # User who triggered the consumption
    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), 
        ForeignKey("user.id", ondelete="CASCADE"), 
        index=True, 
        nullable=False
    )

    # Session context (Chat Session)
    session_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), 
        ForeignKey("session.id", ondelete="SET NULL"), 
        index=True, 
        nullable=True
    )

    # Type of resource (e.g., MAPBOX_TILE, COMPUTE_SEC)
    resource_type: Mapped[str] = mapped_column(String, index=True, nullable=False)

    # Total quantity consumed in this bucket
    quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # The day this consumption occurred (for daily attribution)
    usage_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)

    # Flexible metadata (e.g., {"basemap_id": "streets"})
    metadata_: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSONB, name="metadata", nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            'user_id', 
            'session_id', 
            'resource_type', 
            'usage_date', 
            'metadata', 
            name='_resource_usage_daily_bucket_uc'
        ),
    )
