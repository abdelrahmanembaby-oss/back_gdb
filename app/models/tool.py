"""Model for tool for agentic workflow."""

from enum import Enum
from typing import Optional
from datetime import datetime
from sqlalchemy import String, Boolean, DateTime, Index
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, BaseModel


class ToolType(str, Enum):
    TOOL = "tool"
    WORKFLOW = "workflow"


class ToolStatus(str, Enum):
    PENDING = "pending"  # Submitted by contributor
    APPROVED = "approved"  # Reviewed by Admin
    REJECTED = "rejected"


class Tool(Base, BaseModel):
    """Tool for agentic workflow."""

    __tablename__ = "tool"
    __table_args__ = (
        Index("idx_tool_name", "name"),
        Index("idx_tool_type", "type"),
        Index("idx_tool_status", "status"),
        Index("idx_tool_deleted_at", "deleted_at"),
    )

    name: Mapped[str] = mapped_column(String, default="other", nullable=False)
    display_name: Mapped[str] = mapped_column(String, default="Other", nullable=False)
    type: Mapped[str] = mapped_column(
        String,
        default=ToolType.TOOL.value,
        index=True,
        nullable=False,
    )

    # New Fields
    description: Mapped[str] = mapped_column(String, default="", nullable=False)

    is_background: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # The actual code
    code: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    function_name: Mapped[Optional[str]] = mapped_column(String, default="main", nullable=True)

    # Security gates
    status: Mapped[str] = mapped_column(
        String,
        default=ToolStatus.PENDING.value,
        index=True,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    
    # visibility: 'user' (exposed to AI agent) | 'system' (internal infrastructure)
    visibility: Mapped[str] = mapped_column(String, default="user", index=True, nullable=False)
    
    # source: 'codebase' (managed in .py files) | 'database' (managed via dynamic code)
    source: Mapped[str] = mapped_column(String, default="database", index=True, nullable=False)
    
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
