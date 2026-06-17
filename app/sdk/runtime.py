"""GriidAi Runtime SDK - Clean interface for dynamic tool code.

This module provides the stable public API for all execution backends.
"""

from contextlib import contextmanager
from typing import Any, Callable, List, Optional, Union

from app.core.execution.contracts import ProgressEvent, LogEvent, TaskEvent
from app.core.execution.payload import TaskExecutionContext

from app.sdk._state import _context_var, _storage_var, _captured_events, _reporter_var
from app.sdk.storage import Storage

class StorageProxy:
    """Proxy for accessing the current task's storage instance."""

    def _instance(self) -> Storage:
        s = _storage_var.get()
        if s is None:
            raise RuntimeError(
                "GriidAi SDK Storage is not available. "
                "This usually means storage was accessed from a background thread. "
                "Use storage only from the main thread of your tool code."
            )
        return s

    def __getattr__(self, name: str):
        """Proxy attribute access to the active task storage instance."""
        return getattr(self._instance(), name)

class TaskContext:
    """Execution context for the current task.

    Provides a clean, attribute-based API for tool authors to access
    task identity and report progress. Most attributes are proxied
    directly from the underlying TaskExecutionContext model.
    """
    def __init__(self):
        """Initialize the task context."""
        self.suppress_progress: bool = False
        self._last_percent: float = -1.0
        self._progress_interceptor: Optional[Callable[[str, float], None]] = None

    @property
    def info(self) -> TaskExecutionContext:
        """Access the raw underlying execution context model."""
        val = _context_var.get()
        if val is None:
            # Provide a safe "dummy" context for uninitialized sync calls
            return TaskExecutionContext(external_id="unknown", session_id="unknown")
        return val

    def __getattr__(self, name: str) -> Any:
        """Proxy attribute access to the underlying info model.

        This ensures that any new fields added to TaskExecutionContext
        are automatically available on the SDK context.
        """
        # We check the __dict__ of TaskExecutionContext to see if the field exists
        if name in TaskExecutionContext.model_fields:
            return getattr(self.info, name)
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    @property
    def reporter(self) -> Any:
        """Access the unified TaskReporter (only available in background workers)."""
        return _reporter_var.get()

    def emit(self, event: TaskEvent) -> None:
        """The single entry point for all platform communication."""
        captured = _captured_events.get()
        if captured is not None:
            # Test Mode: Capture in memory
            captured.append(event)
        else:
            # Production Mode: Standardized stdout pipe
            from app.utils.serialization import json_dumps, sanitize_json_payload

            safe_event = sanitize_json_payload(event.model_dump())
            print(f"[GRIID_EVENT]{json_dumps(safe_event)}", flush=True)

    def _emit_progress(self, message: str, percent: float, data: Optional[dict] = None) -> None:
        """Emit a ProgressEvent directly, bypassing the interceptor.

        Enforces the monotonic guard. Called by report_progress() after
        interception and by workflow step weighting to emit the weighted value.
        """
        new_percent = round(min(100.0, float(percent)), 2)
        if new_percent <= self._last_percent and new_percent < 100.0:
            return
        self._last_percent = new_percent
        from app.utils.serialization import sanitize_json_payload
        safe_data = sanitize_json_payload(data) if data is not None else None
        self.emit(ProgressEvent(message=message, percent=new_percent, data=safe_data))

    def report_progress(self, message: str, percent: Optional[float] = None, data: Optional[dict] = None) -> None:
        """Update the UI progress bar and message.

        When a workflow step interceptor is installed (via begin_workflow),
        the raw child percent is handed off to it for weighted re-emission.
        """
        if self.suppress_progress:
            return

        if self._progress_interceptor is not None and percent is not None:
            self._progress_interceptor(message, percent)
            return

        self._emit_progress(message, percent or 0.0, data)

    def log(self, message: str, level: str = "info") -> None:
        """Write a log message to the platform streaming console."""
        self.emit(LogEvent(message=message, level=level))

    def is_initialized(self) -> bool:
        """Check if the SDK context is active."""
        return _context_var.get() is not None

# Public API singletons
context = TaskContext()
storage = StorageProxy()

def initialize_context(
    model: Optional[Union[TaskExecutionContext, dict]] = None,
    capture_events: bool = False,
    payload=None,
    **kwargs
) -> TaskExecutionContext:
    """Initialize the SDK with a TaskExecutionContext.

    Can be called with a TaskPayload (preferred), an existing context model,
    a dict, or keyword arguments that match the TaskExecutionContext fields.
    """
    if payload is not None:
        from app.core.execution.payload import TaskPayload as _TaskPayload
        if isinstance(payload, _TaskPayload):
            ctx_model = payload.context
        else:
            raise ValueError("payload must be a TaskPayload instance")
    elif isinstance(model, dict):
        ctx_model = TaskExecutionContext(**model)
    elif isinstance(model, TaskExecutionContext):
        ctx_model = model
    elif kwargs:
        ctx_model = TaskExecutionContext(**kwargs)
    else:
        raise ValueError("initialize_context requires a payload, model, dict, or keyword arguments")

    _context_var.set(ctx_model)
    _storage_var.set(Storage())
    _captured_events.set([] if capture_events else None)

    # Initialize state/reporter ONLY if running in a background worker
    if ctx_model.is_background and ctx_model.task_id:
        from app.core.execution.state import TaskExecutionState
        if payload is not None:
            _reporter_var.set(TaskExecutionState(payload))
        else:
            # Fallback: construct a minimal payload so TaskExecutionState has what it needs
            from app.core.execution.payload import TaskPayload as _TaskPayload
            minimal_payload = _TaskPayload(
                function_name="unknown",
                args={},
                context=ctx_model,
            )
            _reporter_var.set(TaskExecutionState(minimal_payload))

    # Reset progress tracking for the new task
    context.suppress_progress = False
    context._last_percent = -1.0
    context._progress_interceptor = None

    if ctx_model.trace_id:
        from app.core.context import set_trace_id
        set_trace_id(ctx_model.trace_id)

    return ctx_model

def get_current_state() -> TaskExecutionContext:
    """Get the raw Pydantic model for the current context."""
    state = _context_var.get()
    if state is None:
        raise RuntimeError("SDK context not initialized")
    return state


def get_session_id() -> str:
    """Get the active session ID from the current runtime context."""
    return str(get_current_state().session_id or "").strip()

def get_events() -> List[TaskEvent]:
    """Return captured events."""
    return _captured_events.get() or []

def reset_context() -> None:
    """Wipe the current SDK context."""
    _context_var.set(None)
    _storage_var.set(None)
    _captured_events.set(None)
    _reporter_var.set(None)

@contextmanager
def task_scope(**kwargs):
    """Context manager for safe SDK lifecycle management."""
    initialize_context(**kwargs)
    try:
        yield
    finally:
        reset_context()
