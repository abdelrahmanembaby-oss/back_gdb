"""TaskPayload - Standardized input for all execution backends.

This module defines the data structures passed between the orchestration
layer (tool_registry) and execution backends (Celery, etc.).

Key design decisions:
- JSON serialization only (no pickle) for security and portability
- Immutable context passed to every task
- Configuration separate from payload for flexibility
"""

from typing import Any, Dict, Optional
from pydantic import BaseModel, Field
from app.models.task import TaskExecutor


class TaskExecutionContext(BaseModel):
    """Immutable execution context passed between orchestration layer and executors.

    This is the serializable DTO for task dispatch. For runtime SDK context
    used in tool code, see app.sdk.runtime.TaskContext.
    """
    task_id: Optional[str] = None  # Internal DB task ID (UUID)
    parent_task_id: Optional[str] = None # ID of the parent task
    external_id: str = "unknown"   # Executor-specific ID (Celery task ID, etc.)
    session_id: str = "unknown"
    toolcall_id: Optional[str] = None
    user_id: Optional[str] = None
    workspace_path: Optional[str] = None
    is_background: bool = False
    trace_id: Optional[str] = None
    # Pre-resolved alias→UUID map so workers can resolve storage.get_path("ALIAS")
    # without a DB call. Populated by the dispatcher at dispatch time.
    asset_aliases: Dict[str, str] = Field(default_factory=dict)
    model_config = {"frozen": True}


class TaskConfig(BaseModel):
    """Execution configuration for a task."""
    timeout_seconds: int = Field(default=300, ge=1, le=604800) # Up to 7 days
    executor_type: str = TaskExecutor.CLOUD_RUN.value

    # Hardware sizing (resolved from Job tier by dispatcher)
    tier_name: Optional[str] = None
    cpu_count: int = 2
    memory_mib: int = 4096

    # GCP Batch specifics
    machine_type: Optional[str] = None
    provisioning_model: str = "STANDARD"  # STANDARD or SPOT
    ssd_count: int = 0  # Number of 375GB Local SSD units to attach


class TaskPayload(BaseModel):
    """Standardized payload for all executors.

    This is the contract between tool_registry and execution backends.
    All fields must be JSON-serializable.
    """
    function_name: str              # Entry point function name
    args: Dict[str, Any]            # JSON-serializable arguments
    context: TaskExecutionContext
    config: TaskConfig = Field(default_factory=TaskConfig)
    code: Optional[str] = None      # Testing-only inline code override

    # Optional metadata
    tool_name: Optional[str] = None
    tool_display_name: Optional[str] = None
    source: str = "database"  # 🔹 codebase | database
    # compute removed: tier selection is internal-only and encoded in TaskConfig

    def execution_args(self) -> Dict[str, Any]:
        """Business args merged with platform context args, ready for subprocess injection."""
        merged = dict(self.args)
        merged["session_id"] = self.context.session_id
        if self.context.toolcall_id:
            merged["toolcall_id"] = self.context.toolcall_id
        if self.context.user_id:
            merged["user_id"] = self.context.user_id
        return merged

    def to_json(self) -> str:
        """Serialize to JSON string (safe, portable)."""
        return self.model_dump_json()

    @classmethod
    def from_json(cls, data: str) -> "TaskPayload":
        """Deserialize from JSON string."""
        return cls.model_validate_json(data)
