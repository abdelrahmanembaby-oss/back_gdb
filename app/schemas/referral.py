"""Referral schemas for the application."""

from datetime import datetime
from typing import Optional
from uuid import UUID
from pydantic import BaseModel, Field, EmailStr


class GeneralResponse(BaseModel):
    """General response for simple API actions."""
    success: bool
    message: str


class ReferralInviteRequest(BaseModel):
    """Request schema for sending an email invite."""
    email: EmailStr
    name: Optional[str] = Field(None, description="Optional name of the person being invited")
    personal_message: Optional[str] = Field(None, description="Optional personal message")


class ReferralStats(BaseModel):
    """Stats for the referral dashboard."""
    total_invited: int = Field(0, description="Total number of users invited")
    signed_up: int = Field(0, description="Number of users who signed up")
    qualified: int = Field(0, description="Number of users who are qualified")
    pending_qualification: int = Field(0, description="Number of signed-up referrals waiting for qualification")
    rewards_earned: float = Field(0.0, description="Total dollar value of rewards granted")
    next_reward_tier: str = Field("", description="Description of the next reward tier")
    next_tier_count: int = Field(1, description="Number of qualified referrals needed for next tier")
    next_tier_remaining: int = Field(1, description="Additional qualified referrals required to reach next tier")
    progress_basis: str = Field(
        "qualified_referrals",
        description="Metric used for progress calculation",
    )
    progress_percent: float = Field(0.0, description="Progress percentage to next tier")
    qualification_window_hours: int = Field(48, description="Hours required before a signup can qualify")
    next_qualification_at: Optional[datetime] = Field(None, description="Earliest pending referral qualification time (UTC)")
    next_qualification_in_seconds: Optional[int] = Field(
        None,
        description="Seconds until the next pending referral qualifies (0 if already due)",
    )


class ReferralListItem(BaseModel):
    """Item for the referral history list."""
    id: UUID
    referred_user_name: str
    email: str
    status: str
    reward_granted: bool
    created_at: datetime
    qualified_at: Optional[datetime] = None
    qualifies_at: Optional[datetime] = None
    qualifies_in_seconds: Optional[int] = None


class ReferralLinkResponse(BaseModel):
    """Response containing the user's referral link."""
    referral_code: str
    referral_link: str
