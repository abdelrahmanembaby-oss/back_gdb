"""This file contains the user model for the application."""

from typing import (
    TYPE_CHECKING,
    List,
    Optional,
)

import bcrypt
import anyio
import sqlalchemy as sa
from sqlalchemy import String, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, BaseModel, SoftDeleteMixin

if TYPE_CHECKING:
    from app.models.session import Session
    from app.models.password_reset_token import PasswordResetToken
    from app.models.user_role import UserRole
    from app.models.auth_session import UserAuthSession
    from app.models.referral import Referral
    from app.models.credit_transaction import CreditTransaction


class User(Base, BaseModel, SoftDeleteMixin):
    """User model for storing user accounts.

    Attributes:
        id: The primary key (UUIDv7)
        email: User's email (unique)
        hashed_password: Bcrypt hashed password
        first_name: First name of the user
        last_name: Optional last name of the user
        created_at: When the user was created
        sessions: Relationship to user's chat sessions
    """

    __tablename__ = "user"

    email: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    hashed_password: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    first_name: Mapped[str] = mapped_column(String, nullable=False)
    last_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    google_id: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    profile_picture: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Referral & Credit system
    referral_code: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    current_credit_balance: Mapped[float] = mapped_column(sa.Numeric(precision=12, scale=4), default=0.0, nullable=False)

    # Relationships
    sessions: Mapped[List["Session"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    password_reset_tokens: Mapped[List["PasswordResetToken"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    user_roles: Mapped[List["UserRole"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    auth_sessions: Mapped[List["UserAuthSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    
    # Referral relationships
    referrals_made: Mapped[List["Referral"]] = relationship(
        "Referral", foreign_keys="[Referral.referrer_id]", back_populates="referrer", cascade="all, delete-orphan"
    )
    referral_received: Mapped[Optional["Referral"]] = relationship(
        "Referral", foreign_keys="[Referral.referred_id]", back_populates="referred", cascade="all, delete-orphan", uselist=False
    )
    credit_transactions: Mapped[List["CreditTransaction"]] = relationship(
        "CreditTransaction", back_populates="user", cascade="all, delete-orphan"
    )

    async def verify_password(self, password: str) -> bool:
        """Verify if the provided password matches the hash."""
        if not self.hashed_password:
            return False
        
        return await anyio.to_thread.run_sync(
            bcrypt.checkpw, 
            password.encode("utf-8"), 
            self.hashed_password.encode("utf-8")
        )

    @staticmethod
    async def hash_password(password: str) -> str:
        """Hash a password using bcrypt."""
        def _hash():
            salt = bcrypt.gensalt()
            return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")
            
        return await anyio.to_thread.run_sync(_hash)
