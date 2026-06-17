"""Credit transaction model for tracking user credits."""

from typing import TYPE_CHECKING, Optional, Dict, Any
from uuid import UUID
from datetime import datetime
from sqlalchemy import String, ForeignKey, DateTime, Numeric, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID as PG_UUID, JSONB
from app.models.base import Base, BaseModel

if TYPE_CHECKING:
    from app.models.user import User


class TransactionType:
    REFERRAL_REWARD = "referral_reward"
    COMPUTE_USAGE = "compute_usage"
    MANUAL_ADJUSTMENT = "manual_adjustment"
    EXPIRY = "expiry"


class CreditTransaction(Base, BaseModel):
    """Credit transaction model for tracking user credit ledger.

    Attributes:
        user_id: The user who owns the credits.
        amount: The amount of credits added (+) or removed (-).
        type: The type of transaction.
        metadata: Optional context (e.g., task_id, referral_id).
        expires_at: When these credits expire (if applicable).
    """

    __tablename__ = "credit_transaction"

    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Numeric(precision=12, scale=4), nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False, index=True)
    
    details: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expiry_processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="credit_transactions")
