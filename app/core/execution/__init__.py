"""Execution Core - Unified platform execution engine.

This package unifies internal and dynamic task execution using an
isolated subprocess architecture.
"""

from .runner import execute_tool_logic
from .dispatcher import TaskDispatcher
from .payload import TaskPayload, TaskExecutionContext
from .base import ExecutorRegistry

__all__ = [
    "execute_tool_logic",
    "TaskDispatcher",
    "TaskPayload",
    "TaskExecutionContext",
    "ExecutorRegistry",
]
