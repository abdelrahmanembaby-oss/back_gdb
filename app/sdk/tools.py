"""SDK Tool Mesh interface.

Two ways to invoke a tool from within a workflow:

  sdk.tools.run("name", **kwargs)
      Runs a registered tool in-process. No new DB task row.

  sdk.tools.run_code(code, **kwargs)
      Runs a raw Python snippet in-process.

Workflow authoring:

  @workflow
  def my_workflow(...):
      tools.run(...)  ← each counts as one step

  The @workflow decorator auto-detects step count via AST and calls
  begin_workflow(N) before execution. Progress is automatically weighted.
"""

import ast
import inspect
import logging
import textwrap
import threading
from typing import Any, Callable
import httpx

from app.core.execution.contracts import TaskExecutionResult

logger = logging.getLogger(__name__)


_async_http_client: httpx.AsyncClient | None = None
_async_http_client_lock = threading.Lock()


def _get_async_http_client() -> httpx.AsyncClient:
    global _async_http_client
    if _async_http_client is None:
        with _async_http_client_lock:
            if _async_http_client is None:
                _async_http_client = httpx.AsyncClient(timeout=30)
    return _async_http_client


async def fetch_tool_spec_async(tool_name: str) -> dict:
    """Fetch a dynamic tool's code + function_name from the API."""
    from app.core.config import settings

    headers = {"X-Internal-Token": settings.auth.internal_task_update_token}

    client = _get_async_http_client()
    try:
        resp = await client.get(
            f"{settings.app.internal_api_base_url}{settings.app.api_v1_str}/dev/internal/tool-spec/{tool_name}",
            headers=headers,
        )
        if resp.status_code == 404:
            raise RuntimeError(f"Tool '{tool_name}' not found in DB")
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"Failed to fetch tool spec for '{tool_name}': {e}")


def _fetch_tool_spec(tool_name: str) -> dict:
    """Synchronous wrapper for fetch_tool_spec_async."""
    from app.utils.general import run_async

    return run_async(fetch_tool_spec_async(tool_name))


def _count_workflow_steps(fn: Callable) -> int:
    """Count top-level tools.run() calls via AST.

    Only counts direct method calls on any attribute named 'tools' — not calls
    inside nested functions, loops, or comprehensions, which would misrepresent
    the actual step count.
    """
    try:
        src = textwrap.dedent(inspect.getsource(fn))
        tree = ast.parse(src)

        # Walk only the top-level function body (first FunctionDef found)
        func_body = next((node.body for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)), [])

        count = 0
        for node in ast.walk(ast.Module(body=func_body, type_ignores=[])):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "tools"
            ):
                count += 1
        return count
    except Exception:
        return 0  # If AST fails for any reason, fall back to manual begin_workflow()


def workflow(fn: Callable) -> Callable:
    """Decorator for workflow functions.

    Automatically counts tools.run() calls via AST and calls begin_workflow(N)
    before execution. Workflow authors don't need to declare step counts manually.
    """
    step_count = _count_workflow_steps(fn)
    logger.debug(f"@workflow '{fn.__name__}': detected {step_count} steps via AST")

    def wrapper(*args, **kwargs):
        if step_count > 0:
            tools.begin_workflow(step_count)
        return fn(*args, **kwargs)

    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    wrapper.__griid_type__ = "workflow"  # picked up by @internal_tool to set tool_type in DB
    return wrapper


class ToolMesh:
    """Tool invocation proxy for use within tool and workflow code."""

    def __init__(self):
        self._workflow_total: int = 0
        self._workflow_completed: int = 0

    def begin_workflow(self, total_steps: int) -> None:
        """Set total workflow step count and reset the counter.

        Called automatically by the @workflow decorator. Only call manually
        if you need to override the AST-detected count.
        """
        self._workflow_total = total_steps
        self._workflow_completed = 0

    def run(self, tool_name: str, **kwargs) -> "TaskExecutionResult":
        """Run a registered tool in-process. Returns a TaskExecutionResult."""
        from app.core.agents.tools.internal import get_internal_tool_by_name
        from app.core.execution.utils import load_dynamic_tool_from_code
        from app.sdk import runtime as sdk_runtime

        if not sdk_runtime.context.is_initialized():
            raise RuntimeError("Tool runner is not available in this execution environment.")

        # 1. Resolve Tool Function
        tool_cfg = get_internal_tool_by_name(tool_name)
        if tool_cfg:
            target_func = tool_cfg["func"]
        else:
            spec = _fetch_tool_spec(tool_name)
            target_func = load_dynamic_tool_from_code(spec["code"], spec["function_name"], tool_name)

        return self._invoke(tool_name, target_func, kwargs)

    def run_code(
        self, code: str, function_name: str = "main", step_name: str = "custom_script", **kwargs
    ) -> "TaskExecutionResult":
        """Run a raw Python snippet in-process. Returns a TaskExecutionResult."""
        from app.core.execution.utils import load_dynamic_tool_from_code
        from app.utils.packages import prepare_environment_for_code
        from app.sdk import runtime as sdk_runtime

        if not sdk_runtime.context.is_initialized():
            raise RuntimeError("Code runner is not available in this execution environment.")

        prepare_environment_for_code(code)
        target_func = load_dynamic_tool_from_code(
            code,
            function_name,
            step_name,
        )

        return self._invoke(step_name, target_func, kwargs)

    def _invoke(
        self,
        display_name: str,
        func: Any,
        args: dict,
    ) -> "TaskExecutionResult":
        """Standardized internal invoker for in-process tools. Always returns TaskExecutionResult."""
        from app.core.execution.utils import run_tool_function
        from app.core.execution.contracts import TaskExecutionResult
        from app.sdk import runtime as sdk_runtime

        # 1. Build execution args
        execution_args = args.copy()
        execution_args["session_id"] = sdk_runtime.get_session_id()
        if sdk_runtime.context.toolcall_id:
            execution_args["toolcall_id"] = sdk_runtime.context.toolcall_id
        if sdk_runtime.context.user_id:
            execution_args["user_id"] = sdk_runtime.context.user_id

        # 2. Filter arguments to only what the function accepts
        sig = inspect.signature(func)
        filtered_args = {k: v for k, v in execution_args.items() if k in sig.parameters}

        # 3. Execute with suppressed uploads + weighted progress interception.
        # Storage uploads are always suppressed — workflow controls what enters the catalog.
        # Progress: if begin_workflow() was called, child percent is scaled to this step's
        # slice of total workflow progress. Otherwise suppressed entirely.
        original_upload_suppression = sdk_runtime.storage.suppress_upload
        original_interceptor = sdk_runtime.context._progress_interceptor
        original_suppress = sdk_runtime.context.suppress_progress

        sdk_runtime.storage.suppress_upload = True

        if self._workflow_total > 0:
            # Capture counters at invocation time (closure safety)
            _completed = self._workflow_completed
            _total = self._workflow_total

            def _step_interceptor(message: str, child_pct: float) -> None:
                weighted = (_completed / _total + (child_pct / 100.0) / _total) * 100.0
                sdk_runtime.context._emit_progress(message, weighted)

            sdk_runtime.context._progress_interceptor = _step_interceptor
        else:
            sdk_runtime.context.suppress_progress = True

        try:
            try:
                result = run_tool_function(func, filtered_args)
            except Exception as e:
                raise RuntimeError(f"Sub-tool '{display_name}' failed: {e}") from e

            if result.get("status") == "FAILURE":
                payload = result.get("payload") or {}
                raise RuntimeError(
                    f"Sub-tool '{display_name}' failed: {result.get('message')}; payload={payload}"
                )

            # Advance workflow counter and emit the clean step-complete percent
            if self._workflow_total > 0:
                self._workflow_completed += 1
                step_done_pct = (self._workflow_completed / self._workflow_total) * 100.0
                sdk_runtime.context._emit_progress(result.get("message", display_name), step_done_pct)

            return TaskExecutionResult(
                name=display_name,
                session_id=sdk_runtime.context.session_id,
                status=result.get("status", "SUCCESS"),
                message=result.get("message", ""),
                payload=result.get("payload", {}),
                artifacts=result.get("artifacts", []),
            )
        finally:
            sdk_runtime.storage.suppress_upload = original_upload_suppression
            sdk_runtime.context._progress_interceptor = original_interceptor
            sdk_runtime.context.suppress_progress = original_suppress


tools = ToolMesh()
