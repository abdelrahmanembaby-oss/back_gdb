"""This module provides a context manager for tracking request-scoped data like trace IDs."""

from contextvars import ContextVar, Token
from typing import Optional
import uuid

# Global context for the current trace ID
_trace_id_ctx: ContextVar[Optional[str]] = ContextVar("trace_id", default=None)


def set_trace_id(trace_id: str) -> Token:
    """Set the trace ID for the current context."""
    return _trace_id_ctx.set(trace_id)


def reset_trace_id(token: Token) -> None:
    """Restore the prior trace ID context."""
    _trace_id_ctx.reset(token)


def clear_trace_id() -> None:
    """Clear the current trace ID from context."""
    _trace_id_ctx.set(None)


def get_trace_id() -> Optional[str]:
    """Get the trace ID for the current context."""
    return _trace_id_ctx.get()


def generate_trace_id() -> str:
    """Generate a new unique trace ID."""
    return uuid.uuid4().hex
