"""Referral service for managing user invites and rewards."""

import secrets
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from uuid import UUID

from sqlalchemy import select, func, update
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.logging import logger
from app.models.user import User
from app.models.referral import Referral, ReferralStatus
from app.models.credit_transaction import CreditTransaction, TransactionType
from app.services.database import database_service
from app.schemas.referral import ReferralStats, ReferralListItem
from app.constants.referrals import (
    REFERRAL_MILESTONES, 
    RECURRING_REWARD_CREDITS, 
    RECURRING_REWARD_TYPE,
    REFERRAL_QUALIFICATION_HOURS,
    CREDIT_EXPIRY_DAYS
)


class ReferralService:
    """Service for managing the referral system."""

    def __init__(self, db=database_service):
        self.db = db

    async def generate_unique_referral_code(self) -> str:
        """Generate a unique 8-character referral code."""
        async with self.db.get_session_maker() as session:
            for _ in range(10):
                # Format: GRIID-XXXXXX (6 chars suffix)
                suffix = secrets.token_hex(3).upper()
                code = f"GRIID-{suffix}"
                
                # Check uniqueness
                stmt = select(User).where(User.referral_code == code)
                res = await session.execute(stmt)
                if not res.scalar_one_or_none():
                    return code
            
            # Fallback to longer if collisions occur
            return f"GRIID-{secrets.token_hex(6).upper()}"

    async def get_referral_link(self, user: User) -> str:
        """Get the full referral signup link for a user."""
        base_url = settings.app.frontend_url.rstrip("/")
        return f"{base_url}/signup?ref={user.referral_code}"

    async def send_invite_email(self, user: User, email: str, personal_message: Optional[str] = None):
        """Send an invitation email to a prospective user."""
        from app.core.celery.tasks import send_email_task
        from app.services.email_service import render_email

        referral_link = await self.get_referral_link(user)
        sender_name = f"{user.first_name} {user.last_name or ''}".strip()

        context = {
            "sender_name": sender_name,
            "referral_link": referral_link,
            "referral_code": user.referral_code,
            "personal_message": personal_message,
        }

        rendered = render_email("referral_invite", context)
        send_email_task.delay(
            to_email=email,
            subject=f"Invitation to join GriidAi from {sender_name}",
            html_body=rendered["html"] or "",
            plain_body=rendered["text"],
        )
        logger.info("referral_invite_sent", referrer_id=user.id, recipient_email=email)

    async def create_referral_attribution(
        self, 
        referred_user_id: UUID, 
        referral_code: str,
        signup_ip: Optional[str] = None,
        device_fingerprint: Optional[str] = None,
        session = None
    ) -> Optional[Referral]:
        """Link a new user to their referrer based on the code used."""
        if session:
            return await self._create_attribution_logic(
                session, referred_user_id, referral_code, signup_ip, device_fingerprint
            )
        else:
            async with self.db.get_session_maker() as session:
                result = await self._create_attribution_logic(
                    session, referred_user_id, referral_code, signup_ip, device_fingerprint
                )
                await session.commit()
                return result

    async def _create_attribution_logic(
        self,
        session,
        referred_user_id: UUID, 
        referral_code: str,
        signup_ip: Optional[str] = None,
        device_fingerprint: Optional[str] = None,
    ) -> Optional[Referral]:
        # 1. Find the referrer
        stmt = select(User).where(User.referral_code == referral_code)
        res = await session.execute(stmt)
        referrer = res.scalar_one_or_none()
        
        if not referrer:
            logger.warning("invalid_referral_code_used", code=referral_code, user_id=referred_user_id)
            return None

        if referrer.id == referred_user_id:
            logger.warning("self_referral_blocked", user_id=referred_user_id)
            return None

        # 2. Basic Anti-Abuse Check (Synchronous)
        is_suspicious = await self._is_suspicious_signup_with_session(session, referrer, signup_ip, device_fingerprint)
        
        # 3. Create Referral Record
        referral = Referral(
            referrer_id=referrer.id,
            referred_id=referred_user_id,
            status=ReferralStatus.SIGNED_UP,
            signup_ip=signup_ip,
            device_fingerprint=device_fingerprint
        )
        
        if is_suspicious:
            # We still record it but could mark it for manual review or different status
            logger.info("suspicious_referral_flagged", referrer_id=referrer.id, referred_id=referred_user_id)
        
        session.add(referral)
        await session.flush() # Flush to get ID without committing parent transaction
        
        logger.info("referral_attributed", referrer_id=referrer.id, referred_id=referred_user_id)
        return referral

    async def _is_suspicious_signup_with_session(
        self,
        session,
        referrer: User, 
        signup_ip: Optional[str], 
        device_fingerprint: Optional[str]
    ) -> bool:
        """Detect potential self-referral or bot signups using provided session."""
        if not signup_ip and not device_fingerprint:
            return False
            
        # Check if the referrer has ever used this IP/Device
        from app.models.auth_session import UserAuthSession
        
        stmt = select(UserAuthSession).where(
            UserAuthSession.user_id == referrer.id
        )
        res = await session.execute(stmt)
        sessions = res.scalars().all()
        
        for s in sessions:
            details = s.details or {}
            if signup_ip and details.get("ip") == signup_ip:
                return True
            if device_fingerprint and details.get("user_agent") == device_fingerprint:
                return True
                    
        return False

    async def _is_suspicious_signup(
        self, 
        referrer: User, 
        signup_ip: Optional[str], 
        device_fingerprint: Optional[str]
    ) -> bool:
        """Detect potential self-referral or bot signups."""
        async with self.db.get_session_maker() as session:
            return await self._is_suspicious_signup_with_session(session, referrer, signup_ip, device_fingerprint)

    async def get_user_stats(self, user_id: UUID) -> ReferralStats:
        """Aggregate referral stats for a user."""
        async with self.db.get_session_maker() as session:
            now = datetime.now(timezone.utc)

            # Total Invited
            stmt = select(func.count(Referral.id)).where(Referral.referrer_id == user_id)
            total = await session.scalar(stmt) or 0
            
            # Signed Up
            stmt = select(func.count(Referral.id)).where(
                Referral.referrer_id == user_id,
                Referral.status != ReferralStatus.REJECTED
            )
            signed_up = await session.scalar(stmt) or 0
            
            # Qualified
            stmt = select(func.count(Referral.id)).where(
                Referral.referrer_id == user_id,
                Referral.status.in_([ReferralStatus.QUALIFIED, ReferralStatus.REWARDED])
            )
            qualified = await session.scalar(stmt) or 0

            # Pending qualification (signed up but still in waiting window)
            stmt = select(func.count(Referral.id)).where(
                Referral.referrer_id == user_id,
                Referral.status.in_([ReferralStatus.PENDING, ReferralStatus.SIGNED_UP]),
            )
            pending_qualification = await session.scalar(stmt) or 0

            # Earliest pending referral qualification time
            stmt = (
                select(func.min(Referral.created_at))
                .where(
                    Referral.referrer_id == user_id,
                    Referral.status.in_([ReferralStatus.PENDING, ReferralStatus.SIGNED_UP]),
                )
            )
            earliest_pending_created_at = await session.scalar(stmt)
            next_qualification_at = None
            next_qualification_in_seconds = None
            if earliest_pending_created_at:
                next_qualification_at = earliest_pending_created_at + timedelta(hours=REFERRAL_QUALIFICATION_HOURS)
                next_qualification_in_seconds = max(0, int((next_qualification_at - now).total_seconds()))
            
            # Total Credits Earned from Ledger
            stmt_credits = select(func.sum(CreditTransaction.amount)).where(
                CreditTransaction.user_id == user_id,
                CreditTransaction.type == TransactionType.REFERRAL_REWARD
            )
            credits_earned = await session.scalar(stmt_credits) or 0.0
            
            # Dynamic Milestone Calculation from Constants
            next_tier_count = 1
            next_tier_desc = ""
            
            for milestone in REFERRAL_MILESTONES:
                if qualified < milestone["count"]:
                    next_tier_count = milestone["count"]
                    next_tier_desc = milestone["label"]
                    break
            else:
                # User surpassed all primary milestones
                next_tier_count = qualified + 1
                next_tier_desc = f"Earn {RECURRING_REWARD_TYPE} for referral #{next_tier_count}"

            # Calculate progress relative to current segment
            progress = (qualified / next_tier_count * 100) if next_tier_count > 0 else 100
            next_tier_remaining = max(0, next_tier_count - qualified)
            
            return ReferralStats(
                total_invited=total,
                signed_up=signed_up,
                qualified=qualified,
                pending_qualification=pending_qualification,
                rewards_earned=float(credits_earned),
                next_reward_tier=next_tier_desc,
                next_tier_count=next_tier_count,
                next_tier_remaining=next_tier_remaining,
                progress_basis="qualified_referrals",
                progress_percent=progress,
                qualification_window_hours=REFERRAL_QUALIFICATION_HOURS,
                next_qualification_at=next_qualification_at,
                next_qualification_in_seconds=next_qualification_in_seconds,
            )

    async def list_user_referrals(self, user_id: UUID) -> List[ReferralListItem]:
        """List all referrals made by a user."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(Referral)
                .where(Referral.referrer_id == user_id)
                .options(selectinload(Referral.referred))
                .order_by(Referral.created_at.desc())
            )
            res = await session.execute(stmt)
            referrals = res.scalars().all()

            now = datetime.now(timezone.utc)
            items: List[ReferralListItem] = []
            for r in referrals:
                qualifies_at = None
                qualifies_in_seconds = None
                if r.status in (ReferralStatus.PENDING, ReferralStatus.SIGNED_UP):
                    qualifies_at = r.created_at + timedelta(hours=REFERRAL_QUALIFICATION_HOURS)
                    qualifies_in_seconds = max(0, int((qualifies_at - now).total_seconds()))

                items.append(
                    ReferralListItem(
                        id=r.id,
                        referred_user_name=f"{r.referred.first_name} {r.referred.last_name or ''}".strip(),
                        email=r.referred.email,
                        status=r.status,
                        reward_granted=r.reward_granted,
                        created_at=r.created_at,
                        qualified_at=r.qualified_at,
                        qualifies_at=qualifies_at,
                        qualifies_in_seconds=qualifies_in_seconds,
                    )
                )

            return items

    async def process_qualifications(self):
        """Background task logic to mark referrals as qualified after configured hours."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=REFERRAL_QUALIFICATION_HOURS)
        
        async with self.db.get_session_maker() as session:
            stmt = (
                select(Referral)
                .where(
                    Referral.status == ReferralStatus.SIGNED_UP,
                    Referral.created_at <= cutoff
                )
            )
            res = await session.execute(stmt)
            pending_referrals = res.scalars().all()
            
            for referral in pending_referrals:
                referral.status = ReferralStatus.QUALIFIED
                referral.qualified_at = datetime.now(timezone.utc)
                logger.info("referral_qualified", referral_id=referral.id)
                
            await session.commit()

    async def issue_rewards(self):
        """Background task logic to issue credits/rewards for qualified referrals."""
        async with self.db.get_session_maker() as session:
            stmt = (
                select(Referral)
                .where(
                    Referral.status == ReferralStatus.QUALIFIED,
                    Referral.reward_granted == False
                )
            )
            res = await session.execute(stmt)
            qualified = res.scalars().all()
            
            for referral in qualified:
                # 1. Count how many qualified/rewarded referrals this user ALREADY has
                stmt_count = select(func.count(Referral.id)).where(
                    Referral.referrer_id == referral.referrer_id,
                    Referral.status.in_([ReferralStatus.QUALIFIED, ReferralStatus.REWARDED]),
                    Referral.id != referral.id
                )
                existing_count = await session.scalar(stmt_count) or 0
                current_milestone_num = existing_count + 1
                
                reward_amount = 0.0
                reward_type = None
                
                # Apply Milestones from Constants
                for milestone in REFERRAL_MILESTONES:
                    if current_milestone_num == milestone["count"]:
                        reward_amount = milestone["credit_amount"]
                        reward_type = milestone["reward_type"]
                        break
                else:
                    # Fallback for recurring milestones
                    reward_amount = RECURRING_REWARD_CREDITS
                    reward_type = RECURRING_REWARD_TYPE
                
                if reward_amount > 0:
                    # Calculate expiry: 30 days from now
                    expires_at = datetime.now(timezone.utc) + timedelta(days=CREDIT_EXPIRY_DAYS)
                    
                    await self.add_credits(
                        referral.referrer_id, 
                        reward_amount, 
                        TransactionType.REFERRAL_REWARD,
                        {"referral_id": str(referral.id), "reward_type": reward_type},
                        expires_at=expires_at,
                        session=session
                    )
                
                referral.reward_type = reward_type
                referral.status = ReferralStatus.REWARDED
                referral.reward_granted = True
                
            await session.commit()

    async def process_credit_expiry(self):
        """Reclaim expired credits from user balances."""
        now = datetime.now(timezone.utc)
        
        async with self.db.get_session_maker() as session:
            # Find positive transactions that have expired and haven't been processed
            stmt = (
                select(CreditTransaction)
                .where(
                    CreditTransaction.expires_at < now,
                    CreditTransaction.expiry_processed == False,
                    CreditTransaction.amount > 0
                )
            )
            res = await session.execute(stmt)
            expired_txs = res.scalars().all()
            
            for tx in expired_txs:
                # 1. Fetch current user balance
                stmt_user = select(User).where(User.id == tx.user_id)
                res_user = await session.execute(stmt_user)
                user = res_user.scalar_one_or_none()
                
                if not user:
                    tx.expiry_processed = True
                    continue

                # 2. Determine how much to deduct
                # If user balance is $20 but $50 expired, we only deduct $20 (don't go negative)
                # Alternatively, we could go negative if that's the policy.
                # Here we'll cap at 0 to be user-friendly.
                deduction = min(float(user.current_credit_balance), float(tx.amount))
                
                if deduction > 0:
                    # Record the negative transaction
                    expiry_tx = CreditTransaction(
                        user_id=tx.user_id,
                        amount=-deduction,
                        type=TransactionType.EXPIRY,
                        details={
                            "original_transaction_id": str(tx.id),
                            "expiry_reason": "30-day referral credit expiry"
                        }
                    )
                    session.add(expiry_tx)
                    
                    # Update user balance
                    user.current_credit_balance = float(user.current_credit_balance) - deduction
                    logger.info("credits_expired", user_id=user.id, amount=deduction, original_tx=tx.id)
                
                tx.expiry_processed = True
                
            await session.commit()

    async def add_credits(
        self, 
        user_id: UUID, 
        amount: float, 
        tx_type: str, 
        details: dict = None,
        expires_at: datetime = None,
        session = None
    ):
        """Add credits to a user's balance and record the transaction."""
        if session:
            await self._add_credits_logic(session, user_id, amount, tx_type, details, expires_at)
        else:
            async with self.db.get_session_maker() as session:
                await self._add_credits_logic(session, user_id, amount, tx_type, details, expires_at)
                await session.commit()

    async def _add_credits_logic(self, session, user_id, amount, tx_type, details, expires_at):
        # 1. Update User balance
        stmt = (
            update(User)
            .where(User.id == user_id)
            .values(current_credit_balance=User.current_credit_balance + amount)
        )
        await session.execute(stmt)
        
        # 2. Record Transaction
        tx = CreditTransaction(
            user_id=user_id,
            amount=amount,
            type=tx_type,
            details=details,
            expires_at=expires_at
        )
        session.add(tx)


referral_service = ReferralService()
