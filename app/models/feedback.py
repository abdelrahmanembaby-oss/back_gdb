from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BaseModel


class Feedback(Base, BaseModel):
    __tablename__ = "feedback"

    user_id: Mapped[Optional[sa.UUID]] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    user_name: Mapped[str] = mapped_column(String(255), nullable=False)
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    feedback_type: Mapped[str] = mapped_column(String(100), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    stay_in_touch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())

    status: Mapped[str] = mapped_column(String(50), nullable=False, default="new", server_default="new")
    sentiment_bucket: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)