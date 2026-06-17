from typing import Optional, Dict, Any, TYPE_CHECKING
from uuid import UUID
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from app.models.base import Base, BaseModel, SoftDeleteMixin

if TYPE_CHECKING:
    from app.models.session import Session
    from app.models.files import Asset


class MapConfig(Base, BaseModel, SoftDeleteMixin):
    """Map configuration model for storing map settings and layers.

    Attributes:
        id: Unique ID for the map config (UUIDv7 PK).
        session_id: The session this map config belongs to (UUIDv7 FK).
        asset_id: The asset this map config is visualizing (UUIDv7 FK).
        name: Name of the map configuration.
        description: Optional description.
        config: JSON blob containing the map settings.
    """

    __tablename__ = "map_configs"

    session_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), sa.ForeignKey("session.id", ondelete="CASCADE"), nullable=False)
    asset_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(sa.String, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(sa.String, nullable=True)
    config: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)

    # Relationships
    session: Mapped["Session"] = relationship()
    asset: Mapped[Optional["Asset"]] = relationship()
