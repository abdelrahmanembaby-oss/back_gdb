"""Invite code redemption model for tracking promo code usage."""

from typing import TYPE_CHECKING, Optional
from uuid import UUID

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.invite_code import InviteCode
    from app.models.user import User


class InviteCodeRedemption(Base, BaseModel):
    """A successful redemption of an invite or promo code by a user."""

    __tablename__ = "invite_code_redemption"
    __table_args__ = (
        UniqueConstraint("invite_code_id", "user_id", name="uq_invite_code_redemption_code_user"),
    )

    invite_code_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("invite_code.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    invite_code: Mapped["InviteCode"] = relationship("InviteCode", back_populates="redemptions")
    user: Mapped["User"] = relationship("User")
