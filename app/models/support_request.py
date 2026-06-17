from typing import Optional

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BaseModel


class SupportRequest(Base, BaseModel):
    __tablename__ = "support_request"

    ticket_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)

    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    category: Mapped[str] = mapped_column(String(100), nullable=False)
    priority: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="new",
        server_default="new",
    )

    source: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)