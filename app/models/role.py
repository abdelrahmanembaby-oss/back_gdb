"""This file contains the role model for role-based access control."""

from typing import TYPE_CHECKING, List
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, InternalBaseModel

if TYPE_CHECKING:
    from app.models.user_role import UserRole


class Role(Base, InternalBaseModel):
    """Role model for storing user roles.

    Attributes:
        id: Primary key (Integer PK).
        name: Name of the role (unique).
    """

    __tablename__ = "role"

    name: Mapped[str] = mapped_column(sa.String, unique=True, index=True)
    
    # Relationships
    user_roles: Mapped[List["UserRole"]] = relationship(back_populates="role", cascade="all, delete-orphan")
