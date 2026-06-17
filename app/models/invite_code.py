"""Invite code model for tracking early adopter onboarding."""

from typing import TYPE_CHECKING, Optional, Dict, Any, List
from uuid import UUID
from datetime import datetime
from sqlalchemy import String, ForeignKey, DateTime, Boolean, Integer
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID as PG_UUID, JSONB
from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.user import User
    from app.models.invite_code_redemption import InviteCodeRedemption


class InviteCodeStatus:
    PENDING = "pending"
    USED = "used"
    UNSUBSCRIBED = "unsubscribed"
    EXPIRED = "expired"


class InviteCode(Base, BaseModel):
    """InviteCode model for tracking single-use invites.

    Attributes:
        code: The unique invite code (e.g., GRIID-ASIA-XXXX).
        email: The email address of the intended invitee.
        name: The name of the intended invitee.
        region: The geographical region (Asia, America, Europe, etc.).
        status: Current status of the code (pending, used).
        lead_data: JSON blob for additional marketing data (LinkedIn, Title, etc.).
        used_by_id: The ID of the user who consumed this code.
        used_at: When the code was consumed.
    """

    __tablename__ = "invite_code"

    code: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    region: Mapped[str] = mapped_column(String, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String, default=InviteCodeStatus.PENDING, index=True, nullable=False)
    host_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    email_request: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    follower_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    social_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    is_group_code: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    
    lead_data: Mapped[Dict[str, Any]] = mapped_column(JSONB, default={}, server_default="{}", nullable=False)
    
    used_by_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("user.id", ondelete="SET NULL"), nullable=True, index=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    used_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[used_by_id])
    redemptions: Mapped[List["InviteCodeRedemption"]] = relationship(
        "InviteCodeRedemption",
        back_populates="invite_code",
        cascade="all, delete-orphan",
        order_by="InviteCodeRedemption.created_at.desc()",
    )

    @property
    def redemption_count(self) -> int:
        return len(self.redemptions or [])

    @property
    def latest_joined_at(self) -> Optional[datetime]:
        if self.redemptions:
            return self.redemptions[0].created_at
        return self.used_at

    @property
    def effective_status(self) -> str:
        if self.status == InviteCodeStatus.UNSUBSCRIBED:
            return InviteCodeStatus.UNSUBSCRIBED
        if self.status == InviteCodeStatus.USED or self.redemption_count > 0:
            return InviteCodeStatus.USED
        return self.status

    @property
    def can_delete(self) -> bool:
        return (
            self.status == InviteCodeStatus.PENDING
            and self.used_by_id is None
            and self.redemption_count == 0
        )

    @property
    def can_edit(self) -> bool:
        return self.status != InviteCodeStatus.UNSUBSCRIBED
