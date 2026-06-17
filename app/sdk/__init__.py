"""GriidAi SDK - Clean interface for dynamic tool code.

This module provides a stable API that works across all execution backends
(Celery, Cloud Run). User code should import from here, not from
internal app modules.

Usage in dynamic tools:
    from app.sdk import context, storage, ToolResult

    def my_tool(file_id: str):
        context.report_progress("Reading input...", percent=10)
        local_path = storage.get_path(file_id)
        with open(local_path, "r") as f:
            data = f.read()

        context.report_progress("Writing output...", percent=80)
        with open("output.json", "w") as f:
            import json
            json.dump({"data": data}, f)
        return ToolResult(
            message="Done",
            artifacts=[{"path": "output.json", "file_format": "json"}]
        )

Or with the alias (when running in executor):
    from griidai_sdk import context, storage
"""

from .runtime import context, storage, initialize_context
from .db import db
from .tools import tools
from .types import AssetID
from .duckdb import duckdb
from app.core.execution.contracts import ToolResult

__all__ = ["context", "storage", "initialize_context", "db", "tools", "ToolResult", "AssetID", "duckdb"]
