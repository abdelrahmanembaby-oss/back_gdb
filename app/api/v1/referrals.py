"""Referral and credit endpoints for the API."""

from typing import List
from fastapi import APIRouter, Depends
from app.api.v1.auth import get_current_user
from app.models.user import User
from app.schemas.referral import (
    ReferralStats, 
    ReferralListItem, 
    ReferralLinkResponse,
    ReferralInviteRequest,
    GeneralResponse
)
from app.services.referral_service import referral_service

router = APIRouter()


@router.get("/stats", response_model=ReferralStats)
async def get_referral_stats(user: User = Depends(get_current_user)):
    """Get referral statistics for the current user."""
    return await referral_service.get_user_stats(user.id)


@router.get("/history", response_model=List[ReferralListItem])
async def get_referral_history(user: User = Depends(get_current_user)):
    """Get a list of users referred by the current user."""
    return await referral_service.list_user_referrals(user.id)


@router.get("/link", response_model=ReferralLinkResponse)
async def get_referral_link(user: User = Depends(get_current_user)):
    """Get the user's referral code and link."""
    link = await referral_service.get_referral_link(user)
    return ReferralLinkResponse(
        referral_code=user.referral_code,
        referral_link=link
    )


@router.post("/invite", response_model=GeneralResponse)
async def send_referral_invite(
    invite: ReferralInviteRequest,
    user: User = Depends(get_current_user)
):
    """Send an invitation email to a prospective user."""
    try:
        await referral_service.send_invite_email(
            user=user,
            email=str(invite.email),
            personal_message=invite.personal_message
        )
        return GeneralResponse(
            success=True,
            message=f"Invitation sent successfully to {invite.email}"
        )
    except Exception as e:
        return GeneralResponse(
            success=False,
            message=f"Failed to send invitation: {str(e)}"
        )
