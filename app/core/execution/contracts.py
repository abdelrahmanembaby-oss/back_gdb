from typing import Any, Literal, Optional, Dict, List
from uuid import UUID
from pydantic import BaseModel, Field
import time

# ---------------------------------------------------------------------------
# Slot key convention for AssetManifestEntry.slots
# ---------------------------------------------------------------------------
SLOT_DATA = "data"
SLOT_VIZ = "viz"
SLOT_ORIGINAL = "original"


def sidecar_slot_key(fmt: str) -> str:
    """Return the canonical slot key for a sidecar file of the given format."""
    return f"sidecar:{fmt}"


class TaskEvent(BaseModel):
    """Base contract for all task-related communication."""
    timestamp: float = Field(default_factory=time.time)
    type: str

class ProgressEvent(TaskEvent):
    """Fired when a tool wants to update the UI progress bar."""
    type: Literal["progress"] = "progress"
    percent: float
    message: str
    data: Optional[Dict[str, Any]] = None

class LogEvent(TaskEvent):
    """Fired for internal worker logging/streaming."""
    type: Literal["log"] = "log"
    level: Literal["debug", "info", "warning", "error"] = "info"
    message: str

class ResourceUsage(BaseModel):
    """Actual hardware utilization metrics captured during execution."""
    cpu_min: float = 0.0
    cpu_max: float = 0.0
    cpu_avg: float = 0.0
    mem_min_mib: float = 0.0
    mem_max_mib: float = 0.0
    mem_avg_mib: float = 0.0

class ResultEvent(TaskEvent):
    """Fired once at the very end to return data."""
    type: Literal["result"] = "result"
    payload: Dict[str, Any]
    resources: Optional[ResourceUsage] = None
    io_metrics: Optional[Dict[str, Any]] = None

class ErrorEvent(TaskEvent):
    """Fired when something blows up."""
    type: Literal["error"] = "error"
    error: str
    traceback: Optional[str] = None
    failure_code: Optional[str] = None
    error_details: Optional[Dict[str, Any]] = None


class ToolResult(BaseModel):
    """Typed structured return value for internal tools."""
    message: str = "Success"
    status: str = "SUCCESS"
    payload: Dict[str, Any] = Field(default_factory=dict)
    failure_code: Optional[str] = None
    error_details: Optional[Dict[str, Any]] = None
    artifacts: List[Dict[str, Any]] = Field(default_factory=list)

    model_config = {"extra": "allow"}

class TaskExecutionResult(ToolResult):
    """The canonical result type for all tool executions."""
    task_id: Optional[UUID] = None
    external_id: Optional[str] = None
    session_id: Optional[UUID] = None
    name: Optional[str] = None
    toolcall_id: Optional[str] = None
    resources: Optional[ResourceUsage] = None
    io_metrics: Optional[Dict[str, Any]] = None
