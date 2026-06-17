# app/models/llm_usage.py

from typing import Optional
from uuid import UUID

from sqlalchemy import String, Integer, Float, Index, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BaseModel


class LLMUsageLog(Base, BaseModel):
    __tablename__ = "llm_usage_logs"

    # Foreign keys / identifiers
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("session.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    # Model info
    model: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)

    routing_category: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    call_type: Mapped[str] = mapped_column(String, nullable=False)

    # Token usage
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)

    # Cost
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)

    # Prompt preview
    prompt_preview: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("idx_llm_usage_user_created", "user_id", "created_at"),
        Index("idx_llm_usage_session_created", "session_id", "created_at"),
        Index("idx_usage_date_model", "created_at", "model"),
        Index("idx_usage_date_provider", "created_at", "provider"),
    )