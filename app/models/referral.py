"""Referral model for tracking user invites."""

from typing import TYPE_CHECKING, Optional
from uuid import UUID
from datetime import datetime
from sqlalchemy import String, ForeignKey, DateTime, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.user import User


class ReferralStatus:
    PENDING = "pending"
    SIGNED_UP = "signed_up"
    QUALIFIED = "qualified"
    REWARDED = "rewarded"
    REJECTED = "rejected"


class Referral(Base, BaseModel):
    """Referral model for tracking user invites.

    Attributes:
        referrer_id: The user who sent the invite.
        referred_id: The user who joined.
        status: Current status of the referral.
        reward_granted: Whether the reward has been issued.
        signup_ip: IP address of the referred user at signup.
        device_fingerprint: Browser fingerprint of the referred user.
        qualified_at: When the referral met qualification criteria.
    """

    __tablename__ = "referral"

    referrer_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    referred_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True, unique=True)
    
    status: Mapped[str] = mapped_column(String, default=ReferralStatus.PENDING, nullable=False, index=True)
    reward_granted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reward_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    
    signup_ip: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    device_fingerprint: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    
    qualified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    referrer: Mapped["User"] = relationship("User", foreign_keys=[referrer_id], back_populates="referrals_made")
    referred: Mapped["User"] = relationship("User", foreign_keys=[referred_id], back_populates="referral_received")
