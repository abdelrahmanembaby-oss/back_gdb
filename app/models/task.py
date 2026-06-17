"""Task model for tracking async task executions."""

from enum import Enum
from typing import TYPE_CHECKING, Optional, Any, Dict
from uuid import UUID
from sqlalchemy import String, ForeignKey, Index, Float, Numeric, BigInteger
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB, UUID
from app.models.base import Base, BaseModel
from app.constants.task_status import TaskStatus

if TYPE_CHECKING:
    from app.models.session import Session
    from app.models.job import Job


class TaskExecutor(str, Enum):
    CLOUD_RUN = "cloud_run"
    CELERY = "celery"
    BATCH = "batch"


class Task(Base, BaseModel):
    """Task model for storing task executions.

    Attributes:
        id: Internal task ID (UUIDv7 PK).
        external_id: Executor-specific task ID (Cloud Run/etc).
        executor: Execution backend identifier.
        name: Name of the task/tool executed.
        description: Short description of what the task is about.
        status: Current status (e.g., PENDING, PROGRESS, SUCCESS, FAILURE, CANCELLED).
        result: The result returned by the task if successful, or the exception object if failed.
        session_id: Foreign key to the session this task belongs to (UUIDv7).
        details: Optional dictionary containing task-specific metadata, parameters, or context.
        progress_message: Latest progress message (if any).
        progress_percent: Latest progress percent (if any).
        toolcall_id: Optional identifier linking this task to a specific tool invocation.
    """

    __tablename__ = "task"
    __table_args__ = (
        Index("idx_task_session_name", "session_id", "name"),
        Index("idx_task_details_gin", "details", postgresql_using="gin"),
        Index("idx_task_external_id", "external_id", unique=True),
    )

    external_id: Mapped[str] = mapped_column(String, nullable=False)
    executor: Mapped[str] = mapped_column(String, default=TaskExecutor.CLOUD_RUN.value, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String, default="other", nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default=TaskStatus.PENDING.value, nullable=False)
    failure_code: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    result: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    
    # Session ID is a UUIDv7 FK
    session_id: Mapped[UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("session.id", ondelete="CASCADE"), nullable=False)
    
    details: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    progress_message: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    progress_percent: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    toolcall_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    tool_type: Mapped[str] = mapped_column(String, default="tool", nullable=False)
    
    # Hierarchy and Escalation are now UUID FKs
    parent_id: Mapped[Optional[UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("task.id", ondelete="CASCADE"), index=True, nullable=True)
    escalated_from_id: Mapped[Optional[UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("task.id", ondelete="SET NULL"), index=True, nullable=True)
    
    trace_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Resource & Cost tracking
    job_id: Mapped[Optional[int]] = mapped_column(BigInteger, ForeignKey("job.id"), index=True, nullable=True)
    billable_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    estimated_cost: Mapped[Optional[float]] = mapped_column(Numeric(precision=10, scale=6), nullable=True)
    cost_metadata: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)

    # Performance Metrics (Actual Utilization) - Consolidated into JSONB for flexibility
    performance_metrics: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, nullable=True)

    # Relationships
    session: Mapped["Session"] = relationship(back_populates="tasks")
    job: Mapped[Optional["Job"]] = relationship(back_populates="tasks")
