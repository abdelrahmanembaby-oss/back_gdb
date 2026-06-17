from datetime import datetime
from typing import TYPE_CHECKING, Optional
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID
from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.user import User


class PasswordResetToken(Base, BaseModel):
    """Model for password reset tokens.

    Attributes:
        id: Unique identifier (UUIDv7 PK).
        user_id: The user this token belongs to (UUIDv7 FK).
        token_hash: Hashed token for security.
        expires_at: When the token expires.
        used_at: When the token was used.
    """

    __tablename__ = "password_reset_token"

    user_id: Mapped[UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(sa.String, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    used_at: Mapped[Optional[datetime]] = mapped_column(sa.DateTime(timezone=True), nullable=True, default=None)

    user: Mapped["User"] = relationship(back_populates="password_reset_tokens")
