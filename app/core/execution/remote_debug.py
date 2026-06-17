"""Helpers for dispatching temporary inline-code debug jobs to Cloud Run."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Optional

from app.core.execution.cloud_run_executor import CloudRunExecutor
from app.core.execution.payload import TaskConfig, TaskExecutionContext, TaskPayload


DEFAULT_LOCATION = "us-east1"
DEFAULT_TIER = "cloudrun_m"


def build_inline_debug_payload(
    *,
    function_name: str,
    code: str,
    args: dict[str, Any],
    tier: str = DEFAULT_TIER,
    tool_name: Optional[str] = None,
    tool_display_name: Optional[str] = None,
    session_id: Optional[str] = None,
    workspace_prefix: str = "remote-debug",
) -> TaskPayload:
    """Build a testing-only inline-code payload for remote worker execution."""
    debug_session_id = session_id or str(uuid.uuid4())
    debug_workspace = f"/tmp/{workspace_prefix}-{uuid.uuid4().hex[:8]}"

    context = TaskExecutionContext(
        task_id=str(uuid.uuid4()),
        external_id=str(uuid.uuid4()),
        session_id=debug_session_id,
        workspace_path=debug_workspace,
        is_background=True,
    )
    return TaskPayload(
        function_name=function_name,
        args=args,
        context=context,
        config=TaskConfig(executor_type="cloud_run", tier_name=tier),
        code=code,
        tool_name=tool_name or function_name,
        tool_display_name=tool_display_name or function_name,
        source="inline_code",
    )


async def dispatch_inline_debug(
    *,
    function_name: str,
    code: str,
    args: dict[str, Any],
    tier: str = DEFAULT_TIER,
    location: str = DEFAULT_LOCATION,
    tool_name: Optional[str] = None,
    tool_display_name: Optional[str] = None,
    session_id: Optional[str] = None,
    workspace_prefix: str = "remote-debug",
) -> str:
    """Dispatch a temporary inline-code debug job to Cloud Run."""
    payload = build_inline_debug_payload(
        function_name=function_name,
        code=code,
        args=args,
        tier=tier,
        tool_name=tool_name,
        tool_display_name=tool_display_name,
        session_id=session_id,
        workspace_prefix=workspace_prefix,
    )
    executor = CloudRunExecutor(location=location)
    return await executor.send(payload.to_json())


def load_code_file(path: str | Path) -> str:
    """Read a code file from disk."""
    return Path(path).read_text(encoding="utf-8")
