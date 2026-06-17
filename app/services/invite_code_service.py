"""Invite code service for managing early adopter onboarding."""

import secrets
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from uuid import UUID

from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.core.logging import logger
from app.models.invite_code import InviteCode, InviteCodeStatus
from app.models.invite_code_redemption import InviteCodeRedemption
from app.services.database import database_service


SUPPORTED_REGIONS = {"Asia", "America", "Europe", "Africa+Middle-east"}


class InviteCodeService:
    """Service for managing the invite-only onboarding system."""

    def __init__(self, db=database_service):
        self.db = db

    async def generate_unique_code(self, region: str = "GLOBAL") -> str:
        """Generate a generic unique invite code: GRIID-[RANDOM_HEX]."""
        async with self.db.get_session_maker() as session:
            for _ in range(10):
                # Industry Standard: 6-8 char alphanumeric slug
                suffix = secrets.token_hex(4).upper() # 8 chars
                code = f"GRIID-{suffix}"
                
                # Check uniqueness
                stmt = select(InviteCode).where(InviteCode.code == code)
                res = await session.execute(stmt)
                if not res.scalar_one_or_none():
                    return code
            
            # Fallback to longer suffix if collisions occur
            return f"GRIID-{secrets.token_hex(6).upper()}"

    @staticmethod
    def build_lead_data(
        *,
        host_name: Optional[str],
        email_request: bool,
        follower_count: Optional[int],
        social_url: Optional[str],
        title: Optional[str],
        location: Optional[str],
        is_group_code: bool,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        lead_data: Dict[str, Any] = {
            "Host Name": host_name,
            "Email Request": email_request,
            "Followers": follower_count,
            "LinkedIn / Facebook URL": social_url,
            "Title": title,
            "Location": location,
            "Invite Type": "group_promo_code" if is_group_code else "individual_invite",
            "source": source,
        }
        return {key: value for key, value in lead_data.items() if value is not None}

    async def validate_code(self, code: str) -> Optional[InviteCode]:
        """Validate if a code exists and is active. Handles optional prefix."""
        if not code:
            return None
            
        code_upper = code.upper().strip()
        # Handle cases where user forgot the "GRIID-" prefix
        search_codes = [code_upper]
        if not code_upper.startswith("GRIID-"):
            search_codes.append(f"GRIID-{code_upper}")
            
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(selectinload(InviteCode.redemptions))
                .where(
                    InviteCode.code.in_(search_codes),
                    InviteCode.status == InviteCodeStatus.PENDING
                )
            )
            res = await session.execute(stmt)
            return res.scalar_one_or_none()

    async def get_invite_by_email(
        self,
        email: str,
        *,
        include_group_codes: bool = True,
        active_only: bool = False,
    ) -> Optional[InviteCode]:
        """Get an existing invite by email address."""
        if not email:
            return None
        async with self.db.get_session_maker() as session:
            stmt = select(InviteCode).where(InviteCode.email == email)
            if not include_group_codes:
                stmt = stmt.where(InviteCode.is_group_code.is_(False))
            if active_only:
                stmt = stmt.where(InviteCode.status == InviteCodeStatus.PENDING)
            res = await session.execute(stmt)
            return res.scalar_one_or_none()

    async def get_invite_by_code(self, code: str) -> Optional[InviteCode]:
        """Get an existing invite by its unique code. Handles optional prefix."""
        if not code:
            return None
            
        code_upper = code.upper().strip()
        search_codes = [code_upper]
        if not code_upper.startswith("GRIID-"):
            search_codes.append(f"GRIID-{code_upper}")

        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(
                    selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user)
                )
                .where(InviteCode.code.in_(search_codes))
            )
            res = await session.execute(stmt)
            return res.scalar_one_or_none()

    async def mark_code_as_used(self, code: str, user_id: UUID, session=None) -> bool:
        """Mark a code as used by a specific user."""
        logic = self._mark_as_used_logic
        if session:
            return await logic(session, code, user_id)
        else:
            async with self.db.get_session_maker() as session:
                result = await logic(session, code, user_id)
                await session.commit()
                return result

    async def _mark_as_used_logic(self, session, code: str, user_id: UUID) -> bool:
        code_upper = code.upper().strip()
        search_codes = [code_upper]
        if not code_upper.startswith("GRIID-"):
            search_codes.append(f"GRIID-{code_upper}")

        stmt = (
            select(InviteCode)
            .options(selectinload(InviteCode.redemptions))
            .where(
                InviteCode.code.in_(search_codes),
                InviteCode.status == InviteCodeStatus.PENDING
            )
        )
        res = await session.execute(stmt)
        invite = res.scalar_one_or_none()
        if not invite:
            return False

        for redemption in invite.redemptions:
            if redemption.user_id == user_id:
                return False

        redeemed_at = datetime.now(timezone.utc)
        session.add(
            InviteCodeRedemption(
                invite_code_id=invite.id,
                user_id=user_id,
                created_at=redeemed_at,
                updated_at=redeemed_at,
            )
        )

        if invite.is_group_code:
            return True

        invite.status = InviteCodeStatus.USED
        invite.used_by_id = user_id
        invite.used_at = redeemed_at
        return True

    async def create_invite(
        self, 
        email: Optional[str],
        name: str,
        region: str,
        lead_data: Dict[str, Any] = None,
        *,
        host_name: Optional[str] = None,
        email_request: bool = False,
        follower_count: Optional[int] = None,
        social_url: Optional[str] = None,
        is_group_code: bool = False,
        code: Optional[str] = None,
    ) -> InviteCode:
        """Create a new invite record."""
        invite_code = code.upper().strip() if code else await self.generate_unique_code(region)
        async with self.db.get_session_maker() as session:
            invite = InviteCode(
                code=invite_code,
                email=email,
                name=name,
                region=region,
                host_name=host_name,
                email_request=email_request,
                follower_count=follower_count,
                social_url=social_url,
                is_group_code=is_group_code,
                lead_data=lead_data or {},
                status=InviteCodeStatus.PENDING
            )
            session.add(invite)
            await session.commit()
            await session.refresh(invite)
            return invite

    async def sync_invite_from_import(
        self,
        invite_id: UUID,
        *,
        email: Optional[str],
        name: str,
        region: str,
        host_name: Optional[str],
        email_request: bool,
        follower_count: Optional[int],
        social_url: Optional[str],
        is_group_code: bool,
        title: Optional[str],
        location: Optional[str],
        source: Optional[str] = None,
    ) -> Optional[InviteCode]:
        """Update an invite in place from a canonical import row."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user))
                .where(InviteCode.id == invite_id)
            )
            res = await session.execute(stmt)
            invite = res.scalar_one_or_none()
            if invite is None:
                return None

            invite.email = email
            invite.name = name
            invite.region = region
            invite.host_name = host_name
            invite.email_request = email_request
            invite.follower_count = follower_count
            invite.social_url = social_url
            invite.is_group_code = is_group_code
            persisted_source = source if source is not None else (invite.lead_data or {}).get("source")
            invite.lead_data = self.build_lead_data(
                host_name=host_name,
                email_request=email_request,
                follower_count=follower_count,
                social_url=social_url,
                title=title,
                location=location,
                is_group_code=is_group_code,
                source=persisted_source,
            )

            await session.commit()
            await session.refresh(invite)
            return invite

    async def get_onboarding_stats(self) -> Dict[str, Any]:
        """Aggregate stats for the Admin Dashboard."""
        async with self.db.get_session_maker() as session:
            # Total stats
            total_stmt = select(func.count(InviteCode.id))
            active_stmt = select(func.count(InviteCode.id)).where(InviteCode.status == InviteCodeStatus.PENDING)
            group_stmt = select(func.count(InviteCode.id)).where(InviteCode.is_group_code.is_(True))
            redemptions_stmt = select(func.count(InviteCodeRedemption.id))

            individual_codes_stmt = select(func.count(InviteCode.id)).where(InviteCode.is_group_code.is_(False))
            individual_redemptions_stmt = (
                select(func.count(InviteCodeRedemption.id))
                .join(InviteCode, InviteCode.id == InviteCodeRedemption.invite_code_id)
                .where(InviteCode.is_group_code.is_(False))
            )

            total_count = await session.scalar(total_stmt) or 0
            active_count = await session.scalar(active_stmt) or 0
            group_count = await session.scalar(group_stmt) or 0
            redemption_count = await session.scalar(redemptions_stmt) or 0
            individual_codes_count = await session.scalar(individual_codes_stmt) or 0
            individual_redemptions_count = await session.scalar(individual_redemptions_stmt) or 0
            
            # Region breakdown
            region_stmt = (
                select(InviteCode.region, func.count(InviteCode.id))
                .group_by(InviteCode.region)
            )
            region_res = await session.execute(region_stmt)
            region_breakdown = {r: count for r, count in region_res.all()}
            
            # Region usage breakdown
            region_usage_stmt = (
                select(InviteCode.region, func.count(InviteCodeRedemption.id))
                .join(InviteCodeRedemption, InviteCodeRedemption.invite_code_id == InviteCode.id)
                .group_by(InviteCode.region)
            )
            region_usage_res = await session.execute(region_usage_stmt)
            region_usage = {r: count for r, count in region_usage_res.all()}

            return {
                "total_invites": total_count,
                "total_codes": total_count,
                "total_joined": redemption_count,
                "total_redemptions": redemption_count,
                "active_codes": active_count,
                "group_codes": group_count,
                "group_total_redemptions": redemption_count - individual_redemptions_count,
                "onboarding_rate": (individual_redemptions_count / individual_codes_count * 100) if individual_codes_count > 0 else 0,
                "region_breakdown": region_breakdown,
                "region_usage": region_usage
            }

    async def list_invitees(
        self, 
        page: int = 1, 
        page_size: int = 50,
        status: Optional[str] = None,
        region: Optional[str] = None,
        search: Optional[str] = None
    ) -> Dict[str, Any]:
        """List invitees with pagination and filters."""
        async with self.db.get_session_maker() as session:
            stmt = select(InviteCode).options(
                selectinload(InviteCode.used_by),
                selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user),
            )
            if region:
                stmt = stmt.where(InviteCode.region == region)
            if search:
                stmt = stmt.where(
                    (InviteCode.email.ilike(f"%{search}%")) | 
                    (InviteCode.name.ilike(f"%{search}%")) |
                    (InviteCode.code.ilike(f"%{search}%")) |
                    (InviteCode.host_name.ilike(f"%{search}%"))
                )
            
            res = await session.execute(stmt)
            items = res.scalars().all()

            if status == InviteCodeStatus.PENDING:
                items = [item for item in items if item.effective_status == InviteCodeStatus.PENDING]
                items.sort(key=lambda item: item.created_at, reverse=True)
            elif status == InviteCodeStatus.USED:
                items = [item for item in items if item.effective_status == InviteCodeStatus.USED]
                items.sort(key=lambda item: item.latest_joined_at or item.created_at, reverse=True)
            elif status == InviteCodeStatus.UNSUBSCRIBED:
                items = [item for item in items if item.effective_status == InviteCodeStatus.UNSUBSCRIBED]
                items.sort(key=lambda item: item.updated_at, reverse=True)
            else:
                items.sort(key=lambda item: item.created_at, reverse=True)

            total = len(items)
            start = (page - 1) * page_size
            end = start + page_size
            items = items[start:end]
            
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size
            }

    async def list_all_invitees(self) -> list[InviteCode]:
        """Return all invitees for export without pagination."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(
                    selectinload(InviteCode.used_by),
                    selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user),
                )
                .order_by(InviteCode.created_at.desc())
            )
            res = await session.execute(stmt)
            return list(res.scalars().all())

    async def delete_invite(self, invite_id: UUID) -> bool:
        """Delete a specific invite. Only allowed if status is pending."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(selectinload(InviteCode.redemptions))
                .where(InviteCode.id == invite_id)
            )
            res = await session.execute(stmt)
            invite = res.scalar_one_or_none()
            
            if not invite:
                return False
            
            if not invite.can_delete:
                logger.warning(f"attempted_deletion_of_used_invite: {invite_id}")
                return False
                
            await session.delete(invite)
            await session.commit()
            return True

    async def update_invite(
        self,
        invite_id: UUID,
        *,
        name: str,
        host_name: Optional[str],
        email_request: bool,
        follower_count: Optional[int],
        social_url: Optional[str],
        title: Optional[str],
        location: Optional[str],
    ) -> Optional[InviteCode]:
        """Update onboarding support information for an invite."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user))
                .where(InviteCode.id == invite_id)
            )
            res = await session.execute(stmt)
            invite = res.scalar_one_or_none()
            if not invite or not invite.can_edit:
                return None

            invite.name = name
            invite.host_name = host_name
            invite.email_request = email_request
            invite.follower_count = follower_count
            invite.social_url = social_url
            source = (invite.lead_data or {}).get("source")
            invite.lead_data = self.build_lead_data(
                host_name=host_name,
                email_request=email_request,
                follower_count=follower_count,
                social_url=social_url,
                title=title,
                location=location,
                is_group_code=invite.is_group_code,
                source=source,
            )

            await session.commit()
            await session.refresh(invite)
            return invite

    async def mark_unsubscribed(self, invite_id: UUID) -> Optional[InviteCode]:
        """Mark a pending onboarding invite as unsubscribed."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(InviteCode)
                .options(selectinload(InviteCode.redemptions).selectinload(InviteCodeRedemption.user))
                .where(InviteCode.id == invite_id)
            )
            res = await session.execute(stmt)
            invite = res.scalar_one_or_none()
            if not invite:
                return None

            if invite.status != InviteCodeStatus.PENDING or invite.redemption_count > 0:
                return None

            invite.status = InviteCodeStatus.UNSUBSCRIBED
            await session.commit()
            await session.refresh(invite)
            return invite

    @staticmethod
    def normalize_region(region: str) -> str:
        value = (region or "").strip()
        if value not in SUPPORTED_REGIONS:
            raise ValueError(f"Unsupported region '{region}'. Expected one of: {', '.join(sorted(SUPPORTED_REGIONS))}")
        return value


invite_code_service = InviteCodeService()
