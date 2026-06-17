"""System Configuration model for dynamic application settings."""

from typing import Any, Optional
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, InternalBaseModel


class SystemConfig(Base, InternalBaseModel):
    """Configuration storage for the application."""

    __tablename__ = "system_configs"

    key: Mapped[str] = mapped_column(sa.String, unique=True, index=True, nullable=False)
    value: Mapped[Any] = mapped_column(sa.JSON)
    category: Mapped[str] = mapped_column(sa.String, index=True)
    description: Mapped[Optional[str]] = mapped_column(sa.String, default=None, nullable=True)
