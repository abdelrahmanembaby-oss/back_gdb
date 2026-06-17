"""Schemas for task execution status and running-task UI payloads."""

from pydantic import BaseModel, Field
from typing import Optional, Union
from uuid import UUID


class TaskDetailsResponse(BaseModel):
    """Response model for task details.

    Attributes:
        task_id: The unique identifier of the task (UUIDv7).
        display_name: The backend-provided label for the task/tool.
        description: A human-readable description of the task.
        session_id: The identifier of the session this task belongs to (UUIDv7).
        status: The current status of the task (e.g., PENDING, PROGRESS, SUCCESS, FAILURE).
        result: The result of the task if it completed successfully, otherwise None.
        details: Optional dictionary containing task-specific metadata, parameters, or context.
        toolcall_id: Optional identifier linking this task to a specific tool invocation.
    """

    task_id: UUID = Field(..., description="The unique identifier of the task")
    name: str = Field(..., description="Identifier for the task/tool executed")
    display_name: Optional[str] = Field(default=None, description="Display label for the task/tool as provided by the backend")
    description: str = Field(..., description="A human-readable description of the task")
    status: str = Field(..., description="The current status of the task (PENDING, PROGRESS, SUCCESS, FAILURE)")
    failure_code: Optional[str] = Field(default=None, description="Machine-readable code for failures (e.g. OOM)")
    result: Optional[Union[dict, str]] = Field(
        default=None,
        description="The result of the task if it completed successfully, otherwise None",
    )
    session_id: UUID = Field(..., description="The identifier of the session this task belongs to")
    details: Optional[dict] = Field(
        default=None,
        description="Optional dictionary containing task-specific metadata, parameters, or context.",
    )
    message: Optional[str] = Field(default=None, description="Optional message")
    external_id: Optional[str] = Field(default=None, description="Executor-specific task ID")
    executor: Optional[str] = Field(default=None, description="Execution backend")
    allocated_cpu: Optional[float] = Field(default=None, description="Allocated CPU for the task, if known")
    allocated_mem_mib: Optional[int] = Field(default=None, description="Allocated memory in MiB for the task, if known")
    job_name: Optional[str] = Field(default=None, description="Resolved job/tier name used for dispatch")
    machine_type: Optional[str] = Field(default=None, description="Machine type used for batch dispatch, if any")
    provisioning_model: Optional[str] = Field(default=None, description="Batch provisioning model, if any")
    progress_message: Optional[str] = Field(default=None, description="Latest progress message")
    progress_percent: Optional[float] = Field(default=None, description="Latest progress percent")
    toolcall_id: Optional[str] = Field(default=None, description="Optional tool invocation identifier")
    parent_id: Optional[UUID] = Field(default=None, description="ID of the parent task")
    tool_type: str = Field(default="tool", description="The type of tool (tool or workflow)")

    # Resource & Cost tracking (Keep as top-level for billing/summaries)
    billable_duration_seconds: Optional[float] = None
    estimated_cost: Optional[float] = None
    
    # Performance Metrics (Consolidated stats)
    performance_metrics: Optional[dict] = Field(default=None, description="Actual hardware utilization stats (CPU, RAM, I/O)")
