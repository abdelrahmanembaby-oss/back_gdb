"""Shared state for the GriidAi SDK.

Uses ContextVar to provide thread-local and async-task-local isolation
for task execution state.
"""

from contextvars import ContextVar
from typing import Any, Optional, List, TYPE_CHECKING
from app.core.execution.payload import TaskExecutionContext

if TYPE_CHECKING:
    from app.core.execution.state import TaskExecutionState

# 1. The Serializable Data Model (The "Message")
_context_var: ContextVar[Optional[TaskExecutionContext]] = ContextVar("task_context", default=None)

# 2. Event Capture (Used for Testing / Local runs)
_captured_events: ContextVar[Optional[List[Any]]] = ContextVar("captured_events", default=None)

# 3. Storage isolation
_storage_var: ContextVar[Optional[Any]] = ContextVar("task_storage", default=None)

# 4. State/Reporter isolation (TaskExecutionState instance)
_reporter_var: ContextVar[Optional[Any]] = ContextVar("task_reporter", default=None)

