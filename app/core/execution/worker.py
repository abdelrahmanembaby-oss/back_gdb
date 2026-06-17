"""Subprocess Worker - The code that runs inside the isolated process.

This module is the entry point for all tool executions. It initializes the
SDK context, resolves the tool (internal or dynamic), and executes the logic.
"""

import sys
import json
import inspect
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class ProgressSlice:
    """Maps child progress into a reserved parent progress range."""

    start: float
    end: float

    def scale(self, percent: float) -> float:
        """Scale a child `0..100` percent into this slice."""
        bounded = max(0.0, min(100.0, float(percent)))
        return self.start + (bounded / 100.0) * (self.end - self.start)


TOOL_PROGRESS = ProgressSlice(0.0, 70.0)


# 🚀 Diagnostic Import Phase: One-by-one to catch segfaults/ImportErrors early
try:
    from osgeo import gdal
    gdal.UseExceptions()
    if os.getenv("CHECK_DISK_FREE_SPACE") is not None:
        gdal.SetConfigOption("CHECK_DISK_FREE_SPACE", os.getenv("CHECK_DISK_FREE_SPACE"))
except ImportError:
    pass

try:
    from app.utils.packages import prepare_environment_for_code
    from app.core.logging import logger
    from app.sdk import runtime as sdk_runtime
    from app.core.execution.contracts import ResultEvent, ErrorEvent, ResourceUsage
    from app.core.execution.utils import load_dynamic_tool_from_code, run_tool_function, ResourceMonitor
    from app.core.execution.diagnostics import SubprocessExecutionError, exception_error_details
    from app.core.agents.tools.internal import get_internal_tool_by_name
    from app.core.execution.payload import TaskPayload
    from app.utils.files import get_current_workspace
    from app.sdk import db
except BaseException as e:
    import traceback
    error_payload = {
        "type": "error",
        "error": f"Worker import phase crashed: {e}",
        "failure_code": "WORKER_IMPORT_FAILED",
        "error_details": {
            "phase": "worker_import",
            "error_type": e.__class__.__name__,
            "traceback": traceback.format_exc(),
        },
    }
    print(f"[GRIID_EVENT]{json.dumps(error_payload)}", flush=True)
    print(f"WORKER_FATAL: Import phase crashed: {e}", flush=True)
    traceback.print_exc(file=sys.stdout)
    sys.exit(1)


def _emit_error(error: str, *, failure_code: str | None = None, details: dict | None = None, tb: str | None = None) -> None:
    from app.utils.serialization import json_dumps, sanitize_json_payload

    event = ErrorEvent(
        error=error,
        traceback=tb,
        failure_code=failure_code,
        error_details=details,
    )
    safe_event = sanitize_json_payload(event.model_dump())
    print(f"[GRIID_EVENT]{json_dumps(safe_event)}", flush=True)

def _tool_progress_slice(message: str, percent: float, slice_range=TOOL_PROGRESS) -> None:
    scaled = slice_range.scale(percent)
    sdk_runtime.context._emit_progress(message, scaled)


def execute_tool_with_progress_slice(tool_func, args: dict, slice_range=TOOL_PROGRESS):
    """Execute a tool while remapping its progress into the reserved tool slice.
    
    Performs runtime type validation and casting of arguments into Pydantic models
    if the tool function has type hints.
    """
    from pydantic import TypeAdapter
    from typing import get_type_hints

    sig = inspect.signature(tool_func)
    try:
        type_hints = get_type_hints(tool_func, include_extras=True)
    except Exception:
        type_hints = {}

    validated_args = {}
    for param_name, _param in sig.parameters.items():
        if param_name in args:
            val = args[param_name]
            hint = type_hints.get(param_name)
            
            # If there's a type hint, use Pydantic to validate/cast the raw dict/value
            if hint and val is not None:
                try:
                    # TypeAdapter(hint).validate_python(val) handles dict -> Model conversion
                    validated_args[param_name] = TypeAdapter(hint).validate_python(val)
                except Exception as e:
                    logger.warning(f"Worker: Failed to validate argument '{param_name}' for '{tool_func.__name__}': {e}")
                    validated_args[param_name] = val
            else:
                validated_args[param_name] = val

    original_interceptor = sdk_runtime.context._progress_interceptor
    sdk_runtime.context._progress_interceptor = lambda m, p: _tool_progress_slice(m, p, slice_range)
    try:
        return run_tool_function(tool_func, validated_args)
    finally:
        sdk_runtime.context._progress_interceptor = original_interceptor


def publish_tool_artifacts(storage, normalized: dict) -> dict:
    """Publish normalized tool artifacts through the shared artifact pipeline."""
    from app.core.execution.utils import publish_artifacts
    return publish_artifacts(storage, normalized)


def run_worker():
    """Main entry point for subprocess execution.

    Reads config from stdin, emits TaskEvents to stdout.
    """
    # Initialize monitor
    monitor = ResourceMonitor(interval=2.0)
    monitor.start()

    try:
        # 1. Read payload from stdin
        payload_json = sys.stdin.read()
        if not payload_json:
            print("ERROR: No configuration received", file=sys.stderr)
            sys.exit(1)

        payload = TaskPayload.from_json(payload_json)
        tool_name = payload.tool_name
        function_name = payload.function_name
        code = payload.code
        args = payload.execution_args()

        # Recompute workspace_path locally so Cloud Run workers use their own /app/workspace.
        if not payload.context.workspace_path:
            workspace_path = str(
                get_current_workspace(
                    payload.context.session_id,
                    payload.context.task_id,
                ).resolve()
            )
            payload = payload.model_copy(
                update={"context": payload.context.model_copy(update={"workspace_path": workspace_path})}
            )

        # 2. Initialize SDK
        sdk_runtime.initialize_context(payload=payload)

        # 3. Resolve Tool Function
        tool_func = None
        if code:
            prepare_environment_for_code(code)
            tool_func = load_dynamic_tool_from_code(code, function_name, tool_name or function_name)
        else:
            # 1. Check Internal Codebase Tool Path
            tool_cfg = get_internal_tool_by_name(tool_name)

            if tool_cfg:
                tool_func = tool_cfg["func"]
            else:
                # 2. Dynamic DB Fetch Path (Tool-on-Demand)
                logger.info(f"Worker: Fetching tool code for '{tool_name}' from database...")
                tool_db = db.get_tool_by_name(tool_name)

                if not tool_db or not tool_db.get("code"):
                    raise ValueError(f"Tool '{tool_name}' not found in registry or database")

                prepare_environment_for_code(tool_db["code"])
                tool_func = load_dynamic_tool_from_code(tool_db["code"], function_name, tool_name)
                # For dynamic tools, we don't have a spec yet but we could build one if needed.

        # 4. Call the tool function (progress slice 0–70)
        normalized = execute_tool_with_progress_slice(tool_func, args, TOOL_PROGRESS)

        # 4.5. Auto-publish artifacts declared in the tool result
        # Vector data artifacts are normalized through the canonical preprocess path.
        normalized = publish_tool_artifacts(sdk_runtime.storage, normalized)

        # 5. Capture artifacts
        sdk_runtime.context.report_progress("Finishing up...", percent=98)
        sdk_runtime.context.report_progress("Done.", percent=100)

        # Stop monitor and capture stats
        stats = monitor.stop()
        resource_usage = ResourceUsage(**stats)
        io_metrics = sdk_runtime.storage.get_io_metrics()

        # 6. Emit the final result
        event = ResultEvent(
            payload=normalized,
            resources=resource_usage,
            io_metrics=io_metrics
        )
        sdk_runtime.context.emit(event)

        sys.exit(0)

    except MemoryError:
        # A soft OOM caught by Python before the OS kills the process.
        import traceback
        try:
            _emit_error(
                "Task ran out of memory (Soft OOM)",
                failure_code="OOM",
                details={
                    "phase": "worker",
                    "error_type": "MemoryError",
                    "traceback": traceback.format_exc(),
                    "oom_suspected": True,
                },
            )
        except BaseException:
            print("FATAL_ERROR: MemoryError (Soft OOM)", file=sys.stderr, flush=True)
        sys.exit(1)
    except OSError as e:
        import errno
        import traceback
        if getattr(e, "errno", None) in {errno.ENOSPC, errno.EDQUOT}:
            try:
                _emit_error(
                    "Task failed because local disk / ephemeral storage was exhausted",
                    failure_code="DISK_SPACE",
                    details={
                        "phase": "worker",
                        "error_type": "OSError",
                        "errno": e.errno,
                        "traceback": traceback.format_exc(),
                        "disk_space_suspected": True,
                    },
                )
            except BaseException:
                print("FATAL_ERROR: OSError Disk Space", file=sys.stderr, flush=True)
            sys.exit(1)
        try:
            if not isinstance(e, SystemExit):
                details = exception_error_details(e, phase="worker")
                _emit_error(
                    str(e),
                    failure_code=getattr(e, "failure_code", None),
                    details=details,
                    tb=details.get("traceback"),
                )
        except BaseException:
            print(f"FATAL_ERROR: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    except BaseException as e:
        try:
            # We skip reporting ResultEvent for SystemExit to avoid noise,
            # but we definitely log it here.
            if not isinstance(e, SystemExit):
                details = exception_error_details(e, phase="worker")
                visible_error = e.human_message() if isinstance(e, SubprocessExecutionError) else str(e)
                _emit_error(
                    visible_error,
                    failure_code=getattr(e, "failure_code", None),
                    details=details,
                    tb=details.get("traceback"),
                )
            else:
                print(f"WORKER_DEBUG: Process exiting via SystemExit({e})", flush=True)
        except BaseException:
            print(f"FATAL_ERROR: {e}", file=sys.stderr, flush=True)

        # Preserve the original exit code for SystemExit
        if isinstance(e, SystemExit):
            raise
        sys.exit(1)
    finally:
        try:
            sdk_runtime.storage.purge_local()
            sdk_runtime.reset_context()
        except BaseException as cleanup_err:
            logger.debug(f"[Worker] cleanup failed (non-critical): {cleanup_err}")

if __name__ == "__main__":
    try:
        run_worker()
    except BaseException as e:
        import traceback
        if not isinstance(e, SystemExit):
            error_payload = {
                "type": "error",
                "error": f"Worker script crashed during startup: {e}",
                "failure_code": "WORKER_STARTUP_FAILED",
                "error_details": {
                    "phase": "worker_startup",
                    "error_type": e.__class__.__name__,
                    "traceback": traceback.format_exc(),
                },
            }
            print(f"[GRIID_EVENT]{json.dumps(error_payload)}", flush=True)
            print(f"WORKER_FATAL: Worker script crashed during startup: {e}", flush=True)
            traceback.print_exc(file=sys.stdout)
            sys.exit(1)
        else:
            raise
