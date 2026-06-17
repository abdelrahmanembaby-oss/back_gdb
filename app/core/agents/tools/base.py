"""Base utilities for registering codebase-managed tools."""

from typing import Any, Dict, Callable, Optional, Type
from pydantic import BaseModel

from app.schemas.tool import ToolSpec
from .utils import inspect_tool_signature

# Unified registry for ALL codebase-managed tools and system tasks.
# Key: function name. Value: { func, is_background, expose_to_agent, doc }
INTERNAL_TOOL_STORE: Dict[str, Dict[str, Any]] = {}


def internal_tool(
    is_background: bool = False,
    expose_to_agent: bool = True,
    display_name: Optional[str] = None,
    type: str = "tool",
    outputs: Optional[Dict[str, Any]] = None,
    failure_hint: Optional[str] = None,
):
    """Decorator to register a codebase-managed tool or system task.

    Args:
        is_background: Run in a background worker (Celery/Cloud Run).
        expose_to_agent: If False, tool is system-only and hidden from the LLM agent.
                         Use False for infrastructure tasks like preprocess_asset.
        display_name: Optional UI label. Defaults to the raw function name.
        type: 'tool' (atomic) or 'workflow' (composed).
        outputs: Optional dict describing the keys in ToolResult.payload and artifacts.
                 Example: {"artifacts": {"result": "Asset"}, "payload": {"count": "int"}}
        failure_hint: Optional recovery guidance injected into agent-facing errors.
    """
    def decorator(func: Callable):
        name = func.__name__
        resolved_type = getattr(func, "__griid_type__", None) or type

        metadata = inspect_tool_signature(func)

        spec = ToolSpec(
            name=name,
            display_name=display_name or name,
            description=func.__doc__ or "",
            type=resolved_type,
            is_background=is_background,
            source="codebase",
            visibility="user" if expose_to_agent else "system",
            function_name=name,
            auto_size_args=metadata["auto_size_args"],
            return_type=metadata["return_type"],
            outputs=outputs or {},
            failure_hint=failure_hint,
        )

        # We store both the spec and the function reference
        INTERNAL_TOOL_STORE[name] = {
            "spec": spec,
            "func": func
        }
        return func
    return decorator

class InternalTool:
    """Base class for tools defined directly in the codebase."""

    name: str
    display_name: str
    description: str
    visibility: str = "system"
    is_background: bool = False
    args_schema: Optional[Type[BaseModel]] = None

    def __init__(self, func: Callable):
        """Store the wrapped callable."""
        self.func = func
        self.__doc__ = func.__doc__

    async def __call__(self, *args, **kwargs) -> Any:
        """Invoke the wrapped tool."""
        return await self.func(*args, **kwargs)
