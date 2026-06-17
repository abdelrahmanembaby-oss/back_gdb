"""Shared execution utilities for tool running and result normalization."""

import ast
import asyncio
import inspect
import os
import types
import uuid
import threading
import time
import psutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, get_args, get_origin
from app.constants.formats import get_allowed_tool_output_extensions
from app.core.logging import logger
from app.core.execution.contracts import ToolResult
from app.utils.file_handling import determine_file_format


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return max(minimum, default)


def _safe_artifact_label(value: str) -> str:
    label = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(value or ""))
    return label[:96] or "artifact"


class ResourceMonitor:
    """Background sampler for tracking actual hardware utilization.

    Uses psutil to recursively measure the CPU and RAM of the current process
    and all children (e.g. spawned GDAL or Tippecanoe processes).
    """

    def __init__(self, interval: float = 2.0):
        """Initialize the sampler.

        Args:
            interval: Seconds between resource samples.
        """
        self.interval = interval
        self.samples: List[Dict[str, float]] = []
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.process = psutil.Process()

    def start(self):
        """Start the background sampling thread."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> Dict[str, float]:
        """Stop sampling and return aggregated metrics."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                logger.warning("ResourceMonitor: sampling thread still alive after 5s, metrics may be partial")

        if not self.samples:
            return {
                "cpu_min": 0.0, "cpu_max": 0.0, "cpu_avg": 0.0,
                "mem_min_mib": 0.0, "mem_max_mib": 0.0, "mem_avg_mib": 0.0
            }

        cpu_vals = [s["cpu"] for s in self.samples]
        mem_vals = [s["mem"] for s in self.samples]

        return {
            "cpu_min": round(min(cpu_vals), 2),
            "cpu_max": round(max(cpu_vals), 2),
            "cpu_avg": round(sum(cpu_vals) / len(cpu_vals), 2),
            "mem_min_mib": round(min(mem_vals), 2),
            "mem_max_mib": round(max(mem_vals), 2),
            "mem_avg_mib": round(sum(mem_vals) / len(mem_vals), 2),
        }

    def _run(self):
        while not self._stop_event.is_set():
            try:
                # Recursive catch-all for subprocesses
                cpu_pct = 0.0
                mem_bytes = 0

                # Psutil sum of the tree
                main_proc = self.process
                procs = [main_proc] + main_proc.children(recursive=True)

                for p in procs:
                    try:
                        cpu_pct += p.cpu_percent(interval=None)
                        mem_bytes += p.memory_info().rss
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

                self.samples.append({
                    "cpu": cpu_pct,
                    "mem": mem_bytes / (1024 * 1024) # MiB
                })
            except Exception:
                pass
            time.sleep(self.interval)


def normalize_tool_result(result: Any) -> ToolResult:
    """Normalize any tool return value to the canonical ToolResult model.

    Returns a ToolResult (or TaskExecutionResult) object.
    """
    if isinstance(result, ToolResult):
        return result

    if result is None:
        return ToolResult(message="Success", status="SUCCESS")

    if isinstance(result, dict):
        # Handle the common dictionary return pattern
        data = result.copy()
        status = data.pop("status", "SUCCESS")
        message = data.pop("message", "Success" if status == "SUCCESS" else "Task failed")
        artifacts = data.pop("artifacts", [])
        if artifacts is None:
            logger.warning("ToolResult.artifacts was None; normalizing to an empty list")
            artifacts = []
        if not isinstance(artifacts, list):
            raise ValueError("ToolResult.artifacts must be a list of artifact objects")
        payload = data.pop("payload", data) # The rest of the dict becomes the payload if not explicit
        
        return ToolResult(
            status=status,
            message=message,
            artifacts=artifacts,
            payload=payload,
            failure_code=data.get("failure_code"),
            error_details=data.get("error_details")
        )

    if isinstance(result, str):
        return ToolResult(message=result, status="SUCCESS")

    return ToolResult(message="Success", payload={"result": result}, status="SUCCESS")



def run_tool_function(task_func: Any, filtered_args: dict) -> dict:
    """Run a tool function (sync or async) and return a normalized result dict.

    The SDK context (_context_var) must already be set by the caller before
    invoking this. Used by both the Worker and inline run().

    Exceptions are allowed to propagate so the worker can emit a rich structured
    failure event instead of collapsing everything into a generic message.
    """
    if inspect.iscoroutinefunction(task_func):
        try:
            asyncio.get_running_loop()
            # Running event loop detected — avoid nesting by running in a thread
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(asyncio.run, task_func(**filtered_args)).result()
        except RuntimeError:
            result = asyncio.run(task_func(**filtered_args))
    else:
        result = task_func(**filtered_args)

    normalized = normalize_tool_result(result)
    from app.utils.serialization import sanitize_json_payload
    return sanitize_json_payload(normalized.model_dump())


def _is_asset_id_type(arg_type: Any) -> bool:
    """Return True if the type (or any nested type) is annotated as AssetID."""
    if hasattr(arg_type, "__metadata__") and "AssetID" in getattr(arg_type, "__metadata__", ()):
        return True

    origin = get_origin(arg_type)
    if origin is None:
        return False

    return any(_is_asset_id_type(t) for t in get_args(arg_type))


def _resolve_runtime_asset_handle(handle: str) -> str:
    """Resolve an asset alias or handle without requiring local Postgres access."""
    from app.sdk import runtime as sdk_runtime

    resolved = str(handle or "").strip()
    if not resolved or not sdk_runtime.context.is_initialized():
        return resolved

    session_id = str(sdk_runtime.context.session_id or "").strip()
    if not session_id:
        return resolved

    alias_map = dict(getattr(sdk_runtime.context, "asset_aliases", {}) or {})
    try:
        from app.services.assets.aliases import normalize_asset_alias

        normalized = normalize_asset_alias(resolved)
        if normalized and normalized in alias_map:
            return str(alias_map[normalized])
    except Exception:
        pass

    try:
        from app.sdk import db as sdk_db

        runtime_record = sdk_db.get_session_asset_runtime_record(session_id, resolved)
        if isinstance(runtime_record, dict) and runtime_record.get("asset_id"):
            return str(runtime_record["asset_id"])
    except Exception:
        pass

    return resolved

def _artifact_extension_violations(code: str) -> list[str]:
    """AST scan for ToolResult(artifacts=...) with disallowed file extensions.

    Only catches literal strings and f-strings whose final segment is a literal
    (e.g. "output.zip", f"clip_{name}.shp"). Variables are invisible to AST —
    runtime validation in publish_artifacts is the authoritative gate.

    Returns a list of disallowed extension strings found (may have duplicates).
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    allowed = get_allowed_tool_output_extensions()

    def _suffix_from_node(node) -> str | None:
        """Extract a path suffix from a Constant, f-string, or string concat node, or None."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return Path(node.value).suffix.lower() or None
        if isinstance(node, ast.JoinedStr) and node.values:
            last = node.values[-1]
            if isinstance(last, ast.Constant) and isinstance(last.value, str):
                return Path(last.value).suffix.lower() or None
        # "base" + ".ext" — rightmost operand determines the extension
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return _suffix_from_node(node.right)
        return None

    def _check_value(node) -> list[str]:
        violations = []
        # Conditional expression: "out.zip" if x else "out.parquet"
        if isinstance(node, ast.IfExp):
            violations.extend(_check_value(node.body))
            violations.extend(_check_value(node.orelse))
            return violations
        # Direct string/f-string/concat artifact path
        ext = _suffix_from_node(node)
        if ext and ext not in allowed:
            violations.append(ext)
            return violations
        # Dict with "path" key: {"path": "output.zip", ...}
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if isinstance(k, ast.Constant) and k.value == "path":
                    ext = _suffix_from_node(v)
                    if ext and ext not in allowed:
                        violations.append(ext)
        return violations

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_tool_result = (
            (isinstance(func, ast.Name) and func.id == "ToolResult")
            or (isinstance(func, ast.Attribute) and func.attr == "ToolResult")
        )
        if not is_tool_result:
            continue
        for kw in node.keywords:
            if kw.arg != "artifacts":
                continue
            if isinstance(kw.value, ast.Dict):
                for v in kw.value.values:
                    violations.extend(_check_value(v))
            elif isinstance(kw.value, ast.List):
                for v in kw.value.elts:
                    violations.extend(_check_value(v))
            elif isinstance(kw.value, ast.Tuple):
                for v in kw.value.elts:
                    violations.extend(_check_value(v))

    return violations


def _raw_duckdb_violations(tree: ast.AST) -> list[str]:
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "duckdb":
                    violations.append("import duckdb")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "duckdb":
                violations.append("from duckdb import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "connect"
                and isinstance(func.value, ast.Name)
                and func.value.id == "duckdb"
            ):
                violations.append("duckdb.connect(...)")

    return violations


def _has_print_calls(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ):
            return True
    return False


def _forbidden_cog_violations(tree: ast.AST) -> list[str]:
    """Detect forbidden COG creation patterns that bypass the platform's conversion pipeline.

    Catches: driver="COG" or format="COG" keyword args, gdal.BuildOverviews calls,
    .build_overviews() calls, and write_cog() calls.
    """
    violations: list[str] = []

    def _is_cog_string(node) -> bool:
        return isinstance(node, ast.Constant) and str(node.value).upper() == "COG"

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func

        # gdal.BuildOverviews(...) or gdal.Translate(..., format="COG")
        if isinstance(func, ast.Attribute):
            if func.attr == "BuildOverviews":
                violations.append("gdal.BuildOverviews()")
            if func.attr == "build_overviews":
                violations.append(".build_overviews()")
            if func.attr in ("write_cog", "WriteCOG"):
                violations.append(f"{func.attr}()")
        elif isinstance(func, ast.Name):
            if func.id in ("write_cog", "WriteCOG"):
                violations.append(f"{func.id}()")

        # keyword args: driver="COG" or format="COG"
        for kw in node.keywords:
            if kw.arg in ("driver", "format") and _is_cog_string(kw.value):
                violations.append(f'{kw.arg}="COG"')

    return violations


def _whitebox_usage_violations(tree: ast.AST) -> list[str]:
    """Detect common WhiteboxTools wrapper mistakes before runtime.

    The Python wrapper does not always use the same parameter names shown in
    WhiteboxTools CLI docs. Catching the common mismatches early prevents tools
    from claiming missing output artifacts after a no-op or failed call.
    """
    violations: list[str] = []
    whitebox_methods_requiring_dem = {
        "breach_depressions",
        "breach_depressions_least_cost",
        "fill_depressions",
        "fill_depressions_wang_and_liu",
        "fill_depressions_planchon_and_darboux",
        "d8_flow_accumulation",
        "d_inf_flow_accumulation",
        "fd8_flow_accumulation",
        "md_inf_flow_accumulation",
        "extract_streams",
        "flow_accumulation_full_workflow",
        "watershed",
    }
    whitebox_path_methods = whitebox_methods_requiring_dem | {
        "d8_pointer",
        "d_inf_pointer",
        "fd8_pointer",
        "extract_streams",
        "stream_order",
        "strahler_stream_order",
        "raster_streams_to_vector",
        "basins",
    }
    known_bad_method_names = {
        "fill_depressions_wang_liu": "fill_depressions_wang_and_liu",
        "stream_order": "strahler_stream_order",
    }
    has_working_dir = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "set_working_dir"
        for node in ast.walk(tree)
    )
    uses_whitebox = any(
        (isinstance(node, ast.Import) and any(alias.name == "whitebox" or alias.name.startswith("whitebox.") for alias in node.names))
        or (isinstance(node, ast.ImportFrom) and node.module and (node.module == "whitebox" or node.module.startswith("whitebox.")))
        for node in ast.walk(tree)
    )

    def _is_str_call(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "str"
        )

    def _is_zstd_string(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip().upper() == "ZSTD"

    def _contains_zstd_creation_option(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip().upper().startswith(
            ("COMPRESS=ZSTD", "ZSTD_LEVEL")
        )

    def _is_shutil_copy_call(node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            return func.value.id == "shutil" and func.attr in {"copyfile", "copy", "copy2"}
        if isinstance(func, ast.Name):
            return func.id in {"copyfile", "copy", "copy2"}
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue

        method_name = node.func.attr
        if method_name in known_bad_method_names:
            violations.append(f"{method_name}() should be {known_bad_method_names[method_name]}()")
            continue

        if has_working_dir and method_name in whitebox_path_methods:
            if any(_is_str_call(arg) for arg in node.args) or any(
                kw.arg and _is_str_call(kw.value) for kw in node.keywords
            ):
                violations.append(
                    f"{method_name}() should receive filenames after set_working_dir(), not str(Path) values"
                )

        if method_name not in whitebox_methods_requiring_dem:
            continue

        keyword_names = {kw.arg for kw in node.keywords if kw.arg}
        if "i" in keyword_names:
            violations.append(f"{method_name}(i=...) should use dem=... or positional input path")
        if "input" in keyword_names:
            violations.append(f"{method_name}(input=...) should use dem=... or positional input path")
        if "dem" not in keyword_names and len(node.args) < 1:
            violations.append(f"{method_name}() is missing the input DEM argument")
        if method_name != "watershed" and "output" not in keyword_names and len(node.args) < 2:
            violations.append(f"{method_name}() is missing the output raster argument")

    if uses_whitebox:
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value.strip().upper()
                if value == "ZSTD" or value.startswith(("COMPRESS=ZSTD", "ZSTD_LEVEL")):
                    violations.append(
                        "WhiteboxTools pipelines must not create or pass ZSTD-compressed rasters; use LZW, DEFLATE, or uncompressed GeoTIFFs for Whitebox inputs/intermediates"
                    )
                if node.value.strip().lower() == "zstd_level":
                    violations.append(
                        "WhiteboxTools pipelines must not use zstd_level; use LZW, DEFLATE, or uncompressed GeoTIFFs for Whitebox inputs/intermediates"
                    )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_shutil_copy_call(node):
                violations.append(
                    "WhiteboxTools pipelines must not byte-copy storage rasters with shutil.copyfile/copy/copy2; rewrite inputs into work_dir with GDAL/rasterio as LZW, DEFLATE, or uncompressed GeoTIFFs before calling WhiteboxTools"
                )
            for kw in node.keywords:
                if kw.arg and kw.arg.lower() == "compress" and _is_zstd_string(kw.value):
                    violations.append(
                        "WhiteboxTools pipelines must not create or pass ZSTD-compressed rasters; use LZW, DEFLATE, or uncompressed GeoTIFFs for Whitebox inputs/intermediates"
                    )
                if kw.arg and kw.arg.lower() == "zstd_level":
                    violations.append(
                        "WhiteboxTools pipelines must not use zstd_level; use LZW, DEFLATE, or uncompressed GeoTIFFs for Whitebox inputs/intermediates"
                    )
            if any(_contains_zstd_creation_option(arg) for arg in node.args):
                violations.append(
                    "WhiteboxTools pipelines must not create or pass ZSTD-compressed rasters; use LZW, DEFLATE, or uncompressed GeoTIFFs for Whitebox inputs/intermediates"
                )

    return violations


def _sdk_usage_violations(tree: ast.AST) -> list[str]:
    """Detect calls to SDK helpers that are not available in run_python."""
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "get_temp_dir":
            continue
        receiver = node.func.value
        if isinstance(receiver, ast.Name) and receiver.id == "storage":
            violations.append(
                'storage.get_temp_dir() is not available; create a local workspace with Path("work"); work_dir.mkdir(exist_ok=True)'
            )
        elif (
            isinstance(receiver, ast.Attribute)
            and receiver.attr == "storage"
            and isinstance(receiver.value, ast.Name)
            and receiver.value.id in {"sdk", "app"}
        ):
            violations.append(
                'sdk.storage.get_temp_dir() is not available; create a local workspace with Path("work"); work_dir.mkdir(exist_ok=True)'
            )
    return violations


def _has_tool_result_return(tree: ast.AST) -> bool:
    """Check that the code contains a return ToolResult(...) anywhere in the tree."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and (
                (isinstance(value.func, ast.Name) and value.func.id == "ToolResult")
                or (isinstance(value.func, ast.Attribute) and value.func.attr == "ToolResult")
            )
        ):
            return True
    return False


def _tool_result_null_payload_violations(tree: ast.AST) -> bool:
    """Return True if any ToolResult call explicitly passes payload=None."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_tool_result = (
            (isinstance(func, ast.Name) and func.id == "ToolResult")
            or (isinstance(func, ast.Attribute) and func.attr == "ToolResult")
        )
        if not is_tool_result:
            continue
        for kw in node.keywords:
            if kw.arg == "payload" and isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return True
    return False


def _tool_result_failure_status_violations(tree: ast.AST) -> list[str]:
    """Catch failure-looking ToolResult branches that forget status="FAILURE".

    Dynamic tool code often uses early returns for failed processing steps. If
    those branches omit status, ToolResult defaults to SUCCESS, which can make a
    failed analysis look complete while returning no artifacts.
    """
    violations: list[str] = []
    failure_words = ("fail", "failed", "failure", "error", "empty", "missing")

    def _constant_string(node: ast.AST | None) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value.lower()
        return ""

    def _is_empty_artifacts(node: ast.AST | None) -> bool:
        return isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) == 0

    def _payload_has_return_code(node: ast.AST | None) -> bool:
        if not isinstance(node, ast.Dict):
            return False
        for key in node.keys:
            if isinstance(key, ast.Constant) and key.value == "return_code":
                return True
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_tool_result = (
            (isinstance(func, ast.Name) and func.id == "ToolResult")
            or (isinstance(func, ast.Attribute) and func.attr == "ToolResult")
        )
        if not is_tool_result:
            continue

        kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        status = _constant_string(kwargs.get("status")).upper()
        if status == "FAILURE":
            continue

        message = _constant_string(kwargs.get("message"))
        artifacts_empty = _is_empty_artifacts(kwargs.get("artifacts"))
        has_return_code = _payload_has_return_code(kwargs.get("payload"))
        if artifacts_empty and (has_return_code or any(word in message for word in failure_words)):
            violations.append(
                "ToolResult failure branch returns artifacts=[] without status=\"FAILURE\""
            )

    return violations


def validate_dynamic_tool_code(code: str, tool_name: str) -> None:
    """Run centralized static validation for dynamic tool code."""
    try:
        compile(code, "<run_python>", "exec")
    except SyntaxError as e:
        raise ValueError(f"Syntax error in generated code (line {e.lineno}): {e.msg}") from e
    tree = ast.parse(code)

    violations = sorted(set(_artifact_extension_violations(code)))
    if violations:
        allowed = ", ".join(sorted(get_allowed_tool_output_extensions()))
        blocked = ", ".join(violations)
        raise ValueError(
            f"Tool '{tool_name}' declares unsupported artifact extension(s): {blocked}. "
            f"Allowed output formats are: {allowed}."
        )

    duckdb_violations = sorted(set(_raw_duckdb_violations(tree)))
    if duckdb_violations:
        blocked = ", ".join(duckdb_violations)
        raise ValueError(
            f"Tool '{tool_name}' uses forbidden raw DuckDB APIs: {blocked}. "
            "Use `from app.sdk import duckdb` and `duckdb.get_connection()` instead."
        )

    if _has_print_calls(tree):
        raise ValueError(
            f"Tool '{tool_name}' contains print() calls. "
            "Return results via ToolResult(message=..., payload=...) instead of printing them."
        )

    sdk_violations = sorted(set(_sdk_usage_violations(tree)))
    if sdk_violations:
        blocked = "; ".join(sdk_violations)
        raise ValueError(f"Tool '{tool_name}' uses unavailable SDK helpers: {blocked}.")

    whitebox_violations = sorted(set(_whitebox_usage_violations(tree)))
    if whitebox_violations:
        blocked = "; ".join(whitebox_violations)
        raise ValueError(
            f"Tool '{tool_name}' uses invalid WhiteboxTools wrapper calls: {blocked}. "
            "Use the Python wrapper signatures, e.g. "
            "`wbt.set_working_dir(str(work_dir)); status = wbt.fill_depressions('dem.tif', 'filled.tif', fix_flats=True)`, "
            "then verify `status == 0` and that the output file exists before returning it as an artifact."
        )

    if not _has_tool_result_return(tree):
        raise ValueError(
            f"Tool '{tool_name}' never returns a ToolResult(...). "
            "The final return must be a ToolResult(...)."
        )

    if _tool_result_null_payload_violations(tree):
        raise ValueError(
            f"Tool '{tool_name}' returns ToolResult(payload=None). "
            "payload must always be a dict. Use payload={{}} if there is no structured result."
        )

    failure_status_violations = sorted(set(_tool_result_failure_status_violations(tree)))
    if failure_status_violations:
        blocked = "; ".join(failure_status_violations)
        raise ValueError(
            f"Tool '{tool_name}' has ambiguous ToolResult failure handling: {blocked}. "
            "Every failed or empty-output branch must return ToolResult(status=\"FAILURE\", "
            "message=..., payload=..., artifacts=[]), otherwise the platform will mark the "
            "task successful and purge the temporary workspace without publishing outputs."
        )


def load_dynamic_tool_from_code(
    code: str,
    func_name: str,
    tool_name: str,
) -> Any:
    """Compile string code into a function object.

    SECURITY WARNING: This executes arbitrary code. Ensure 'code' is trusted.
    """
    from app.sdk import runtime as sdk_runtime

    validate_dynamic_tool_code(code, tool_name)

    # 1. Create a new module to hold the code
    module = types.ModuleType(f"dynamic_tool_{tool_name}_{uuid.uuid4().hex[:8]}")

    # 2. Populate standard globals
    module.__dict__["__builtins__"] = __builtins__
    module.__dict__["context"] = sdk_runtime.context
    module.__dict__["storage"] = sdk_runtime.storage

    # 3. Execute the code body into the module
    try:
        exec(code, module.__dict__)
    except Exception as e:
        raise ValueError(f"Failed to compile tool code: {e}")

    # 4. Extract the entry point function
    if not hasattr(module, func_name):
        raise ValueError(f"Function '{func_name}' not found in code")

    return getattr(module, func_name)


def _publish_vector_data_artifact(storage, label: str, spec: dict, *, generate_viz: bool) -> list[dict]:
    """Prepare, publish, and optionally tile a vector parquet artifact."""
    from app.services.gis.vector.publish import (
        generate_vector_viz_artifact,
        prepare_vector_artifact_for_publish,
    )
    from app.sdk import runtime as sdk_runtime

    def _report_progress(message: str, percent: float) -> None:
        if sdk_runtime.context.is_initialized():
            sdk_runtime.context.report_progress(message, percent=percent)

    def _publish_direct(path_value: str, publish_spec: dict) -> dict:
        published = storage.publish(path_value, **_filter_publish_kwargs(publish_spec))
        merged = {**publish_spec}
        if isinstance(published, dict):
            merged.update(published)
        return merged

    path = spec.get("path")
    if not path:
        return [spec]

    full_path = storage._resolve_publish_path(path)
    final_asset_id = _resolve_runtime_asset_handle(str(spec.get("asset_id") or uuid.uuid4()))

    existing_asset = None
    try:
        from app.sdk import db as sdk_db
        existing_asset = sdk_db.get_asset(final_asset_id)
    except Exception:
        existing_asset = None

    # Preserve legacy in-place behavior: when updating an existing asset by ID,
    # do not regenerate PMTiles in this path.
    if existing_asset:
        existing_format = str((existing_asset.get("file_format") or "")).lower()
        new_format = determine_file_format(full_path)
        if existing_format and new_format and existing_format != new_format:
            raise ValueError(
                f"Format mismatch: asset '{final_asset_id}' is registered as "
                f"'{existing_format}' but the new file is '{new_format}'. "
                "Verify that the correct asset_id was passed in the artifact."
            )
        resolved_spec = {**spec, "asset_id": final_asset_id}
        return [_publish_direct(path, resolved_spec)]

    _report_progress("Preparing your results...", 70.0)
    prepared = prepare_vector_artifact_for_publish(
        full_path,
        artifact_name=str(spec.get("name") or full_path.stem),
        source_crs_override=storage._discover_source_crs_from_inputs(),
        report_progress=_report_progress,
        progress_start=70.0,
        progress_end=88.0,
    )
    data_spec = {
        **spec,
        "path": str(prepared.data_path),
        "asset_id": final_asset_id,
        "file_format": "geoparquet",
        "purpose": "data",
        "asset_metadata": prepared.asset_metadata,
        "file_metadata": {},
    }

    viz_spec = None
    if generate_viz:
        _report_progress("Creating a map preview...", 90.0)
        try:
            pmtiles_path, viz_file_metadata = generate_vector_viz_artifact(
                prepared,
                root_asset_id=final_asset_id,
                output_dir=prepared.data_path.parent,
            )
            viz_spec = {
                "path": str(pmtiles_path),
                "asset_id": final_asset_id,
                "file_format": "pmtiles",
                "purpose": "viz",
                "file_metadata": viz_file_metadata,
            }
        except Exception as viz_err:
            logger.error(
                "[auto-viz] PMTiles generation failed for artifact '%s' (asset_id=%s); "
                "registering parquet without map preview. Error: %s",
                label,
                final_asset_id,
                viz_err,
                exc_info=True,
            )
    else:
        _report_progress("Saving your results...", 92.0)

    updated = [_publish_direct(str(prepared.data_path), data_spec)]
    if viz_spec is not None:
        viz_published = storage.publish(str(viz_spec["path"]), **_filter_publish_kwargs(viz_spec))
        merged_viz = dict(viz_spec)
        if isinstance(viz_published, dict):
            merged_viz.update(viz_published)
        updated.append(merged_viz)
    return updated


_PUBLISH_KWARGS = frozenset({
    "asset_id", "name", "file_format", "purpose",
    "asset_metadata", "file_metadata", "root_asset_id",
    "parent_asset_id", "container_asset_id", "asset_role", "kind",
})

_ALLOWED_ARTIFACT_PURPOSES = frozenset({
    "data",
    "viz",
    "sidecar",
    "tile_runtime_hints",
    "tile_runtime_index",
})


def _filter_publish_kwargs(d: dict) -> dict:
    """Strip unknown keys so storage.publish(**d) never raises TypeError."""
    return {k: v for k, v in d.items() if k in _PUBLISH_KWARGS}


_PARALLEL_PREPARED_PURPOSES = frozenset({
    "data",
    "viz",
    "sidecar",
})


def _is_parallel_prepared_artifact(storage, spec: dict) -> bool:
    """Return True when an artifact can use the prepared parallel upload path."""
    return _parallel_prepared_artifact_rejection_reason(storage, spec) is None


def _parallel_prepared_artifact_rejection_reason(storage, spec: dict) -> str | None:
    """Return a stable reason when an artifact cannot use prepared parallel publish."""
    if not isinstance(spec, dict) or not spec.get("path") or not spec.get("asset_id"):
        return "missing_path_or_asset_id"

    purpose = str(spec.get("purpose") or "data").strip().lower()
    if purpose not in _PARALLEL_PREPARED_PURPOSES:
        return f"unsupported_purpose:{purpose or 'unknown'}"

    metadata = spec.get("metadata") or spec.get("file_metadata") or {}
    asset_metadata = spec.get("asset_metadata") or {}
    file_format = str(spec.get("file_format") or "").strip().lower()

    if purpose == "data":
        if file_format not in {"", "csv", "geoparquet", "parquet"}:
            return f"unsupported_data_format:{file_format or 'unknown'}"
        return None
    if purpose == "viz":
        return None if file_format in {"", "pmtiles"} else f"unsupported_viz_format:{file_format}"
    if purpose == "sidecar":
        return None
    return f"unsupported_purpose:{purpose or 'unknown'}"


def _parallel_publish_prepared_artifacts_decision(storage, artifacts: list) -> tuple[bool, str | None, dict[str, Any]]:
    if not _env_bool("GCS_ARTIFACT_PARALLEL_UPLOAD_ENABLED", True):
        return False, "disabled_by_env", {}
    if len(artifacts) < 2:
        return False, "artifact_count_below_parallel_threshold", {"artifact_count": len(artifacts)}

    rejections: list[dict[str, Any]] = []
    for index, spec in enumerate(artifacts):
        reason = _parallel_prepared_artifact_rejection_reason(storage, spec)
        if reason is None:
            continue
        if isinstance(spec, dict):
            rejections.append(
                {
                    "index": index,
                    "purpose": str(spec.get("purpose") or "data"),
                    "file_format": str(spec.get("file_format") or ""),
                    "reason": reason,
                }
            )
        else:
            rejections.append({"index": index, "reason": reason})

    if rejections:
        return False, "artifact_not_parallel_prepared", {"rejections": rejections[:20], "rejection_count": len(rejections)}
    return True, None, {}


def _can_parallel_publish_prepared_artifacts(storage, artifacts: list) -> bool:
    decision, _, _ = _parallel_publish_prepared_artifacts_decision(storage, artifacts)
    return decision


def _filter_missing_optional_publish_artifacts(storage, artifacts: list) -> tuple[list, int]:
    """No optional DuckDB/Yosegi runtime artifacts are produced in the PMTiles path."""
    return artifacts, 0


def _prepared_artifact_target_name(
    *,
    full_path: Path,
    asset_id: str,
    file_format: str | None,
    purpose: str,
    file_metadata: dict[str, Any],
    index: int,
) -> str:
    from app.utils.file_handling import get_storage_extension_for_format

    ext = get_storage_extension_for_format(file_format) if file_format else full_path.suffix.lstrip(".")
    version_suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    label_source = (
        file_metadata.get("runtime_path_id")
        or file_metadata.get("part_id")
        or file_metadata.get("index_type")
        or file_metadata.get("zoom_band")
        or f"{full_path.parent.name}__{full_path.stem}"
    )
    if file_metadata.get("part_index") is not None:
        label_source = f"{label_source}__part_{int(file_metadata.get('part_index') or 0):04d}"
    safe_label = _safe_artifact_label(str(label_source))
    stem = f"{asset_id}__{version_suffix}__{purpose}__{index:04d}__{safe_label}"
    return f"{stem}.{ext}" if ext else stem


def _rename_prepared_artifact(
    *,
    full_path: Path,
    asset_id: str,
    file_format: str | None,
    purpose: str,
    file_metadata: dict[str, Any],
    index: int,
) -> tuple[Path, str]:
    human_filename = full_path.name
    target_name = _prepared_artifact_target_name(
        full_path=full_path,
        asset_id=asset_id,
        file_format=file_format,
        purpose=purpose,
        file_metadata=file_metadata,
        index=index,
    )
    if full_path.name == target_name:
        return full_path, human_filename

    target_path = full_path.parent / target_name
    if target_path.exists() and target_path.resolve() != full_path.resolve():
        target_path.unlink()
    full_path.rename(target_path)
    return target_path, human_filename


def _publish_prepared_artifacts_concurrently(storage, artifacts: list[dict]) -> list[dict]:
    """Upload system-prepared artifacts concurrently, then build manifest specs.

    The DB manifest sync still happens only after this function succeeds, so the
    catalog never points at a partially uploaded runtime.
    """
    from app.core.config import settings
    from app.services.storage.factory import get_storage_provider
    from app.utils.general import run_async

    session_id, workspace = storage._get_runtime_context()
    if not session_id:
        raise RuntimeError("Parallel artifact publishing requires an active session context.")
    if storage.suppress_upload:
        raise RuntimeError("Parallel artifact publishing cannot run while uploads are suppressed.")

    prepared: list[dict[str, Any]] = []
    for index, raw_spec in enumerate(artifacts):
        spec = dict(raw_spec)
        purpose = str(spec.get("purpose") or "data").strip().lower()
        file_metadata = dict(spec.get("metadata") or spec.get("file_metadata") or {})
        asset_metadata = dict(spec.get("asset_metadata") or {})
        asset_id = str(spec.get("asset_id") or uuid.uuid4())
        file_format = str(spec.get("file_format") or "").strip().lower() or None

        full_path = storage._resolve_publish_path(spec["path"])
        full_path = storage._sanitize_local_file(full_path)
        if not file_format:
            file_format = determine_file_format(full_path)

        full_path, human_filename = _rename_prepared_artifact(
            full_path=full_path,
            asset_id=asset_id,
            file_format=file_format,
            purpose=purpose,
            file_metadata=file_metadata,
            index=index,
        )
        gcs_key = f"sessions/{session_id}/assets/{full_path.name}"
        prepared.append(
            {
                "spec": spec,
                "asset_id": asset_id,
                "asset_name": spec.get("name"),
                "file_format": file_format,
                "purpose": purpose,
                "file_metadata": file_metadata,
                "asset_metadata": asset_metadata,
                "root_asset_id": spec.get("root_asset_id"),
                "parent_asset_id": spec.get("parent_asset_id"),
                "container_asset_id": spec.get("container_asset_id"),
                "asset_role": spec.get("asset_role"),
                "kind": spec.get("kind"),
                "full_path": full_path,
                "human_filename": human_filename,
                "gcs_key": gcs_key,
                "size": full_path.stat().st_size if full_path.exists() else 0,
            }
        )

    concurrency = _env_int("GCS_ARTIFACT_UPLOAD_CONCURRENCY", 4, minimum=1)
    storage_provider = get_storage_provider()
    bucket = settings.storage.gcs_bucket
    started_at = time.monotonic()

    async def _upload_all() -> None:
        semaphore = asyncio.Semaphore(concurrency)
        uploaded_keys: list[str] = []

        async def _upload_one(item: dict[str, Any]) -> None:
            async with semaphore:
                item_started = time.monotonic()
                size = int(item.get("size") or 0)
                logger.info(
                    "gcs_artifact_upload_started",
                    asset_id=item["asset_id"],
                    purpose=item["purpose"],
                    file=str(item["full_path"]),
                    storage_path=item["gcs_key"],
                    size_bytes=size,
                    concurrency=concurrency,
                )
                await storage_provider.upload_file_from_path(str(item["full_path"]), bucket, item["gcs_key"])
                uploaded_keys.append(item["gcs_key"])
                elapsed = max(time.monotonic() - item_started, 0.001)
                logger.info(
                    "gcs_artifact_upload_finished",
                    asset_id=item["asset_id"],
                    purpose=item["purpose"],
                    storage_path=item["gcs_key"],
                    size_bytes=size,
                    elapsed_ms=round(elapsed * 1000, 2),
                    upload_speed_mb_s=round((size / 1024 / 1024) / elapsed, 2),
                )

        try:
            await asyncio.gather(*(_upload_one(item) for item in prepared))
        except Exception:
            logger.error(
                "gcs_artifact_parallel_upload_failed",
                uploaded_count=len(uploaded_keys),
                total_count=len(prepared),
                exc_info=True,
            )
            if uploaded_keys:
                try:
                    await asyncio.gather(
                        *(storage_provider.delete_file(bucket, key) for key in uploaded_keys),
                        return_exceptions=True,
                    )
                except Exception:
                    logger.warning("gcs_artifact_parallel_upload_cleanup_failed", exc_info=True)
            raise

    logger.info(
        "gcs_artifact_upload_batch_started",
        artifact_count=len(prepared),
        asset_ids=sorted({str(item["asset_id"]) for item in prepared}),
        total_size_bytes=sum(int(item.get("size") or 0) for item in prepared),
        concurrency=concurrency,
    )
    run_async(_upload_all())
    elapsed = max(time.monotonic() - started_at, 0.001)
    logger.info(
        "gcs_artifact_upload_batch_finished",
        artifact_count=len(prepared),
        asset_ids=sorted({str(item["asset_id"]) for item in prepared}),
        total_size_bytes=sum(int(item.get("size") or 0) for item in prepared),
        elapsed_ms=round(elapsed * 1000, 2),
        upload_speed_mb_s=round((sum(int(item.get("size") or 0) for item in prepared) / 1024 / 1024) / elapsed, 2),
        concurrency=concurrency,
    )

    published: list[dict] = []
    workspace_path = str(workspace)
    for item in prepared:
        artifact = storage._build_artifact(
            item["full_path"],
            workspace_path,
            asset_id=item["asset_id"],
            file_format=item["file_format"],
            purpose=item["purpose"],
            file_metadata=item["file_metadata"],
            asset_metadata=item["asset_metadata"],
            asset_name=item["asset_name"],
            root_asset_id=item["root_asset_id"],
            parent_asset_id=item["parent_asset_id"],
            container_asset_id=item["container_asset_id"],
            asset_role=item["asset_role"],
            kind=item["kind"],
            human_filename=item["human_filename"],
            gcs_path=item["gcs_key"],
        )
        storage._meter_file(
            item["full_path"],
            direction="output",
            asset_id=item["asset_id"],
            display_name=item["asset_name"] or item["human_filename"],
            file_format=item["file_format"],
            purpose=item["purpose"],
        )
        published.append(artifact)
    return published


def _validate_artifact_spec(storage, label: str, spec: dict | str) -> dict:
    """Normalize and reject malformed artifact specs before publish routing."""
    from pathlib import Path

    if isinstance(spec, str):
        normalized = {"path": spec}
    elif isinstance(spec, dict):
        normalized = spec.copy()
    else:
        raise ValueError(f"Artifact '{label}' must be a dict or string path")

    path = normalized.get("path")
    if not path or not str(path).strip():
        raise ValueError(f"Artifact '{label}' is missing a path field")

    purpose = str(normalized.get("purpose") or "data").strip().lower()
    if purpose not in _ALLOWED_ARTIFACT_PURPOSES:
        raise ValueError(
            f"Artifact '{label}' has invalid purpose '{purpose}'. "
            f"Allowed values are: {', '.join(sorted(_ALLOWED_ARTIFACT_PURPOSES))}."
        )
    normalized["purpose"] = purpose
    actual_suffix = Path(path).suffix.lower()
    if purpose == "viz" and actual_suffix != ".pmtiles":
        raise ValueError(
            f"Artifact '{label}' is marked as viz but file '{path}' is not a PMTiles artifact."
        )
    if purpose == "data" and actual_suffix == ".pmtiles":
        raise ValueError(
            f"Artifact '{label}' is marked as data but file '{path}' is a PMTiles artifact."
        )

    normalized["path"] = str(path)
    if purpose not in {"tile_runtime_index", "tile_runtime_hints"}:
        normalized.pop("file_format", None)
    return normalized


def publish_artifacts(storage, normalized: dict) -> dict:
    """Publish any artifacts declared in a normalized tool result.

    Returns the updated artifacts list with upload metadata (gcs_path, size, etc.).
    """

    def _validate_output_file(path_str: str) -> tuple[str | None, bool]:
        """Enforce canonical GIS output formats for common extensions."""
        from pathlib import Path

        path = Path(path_str)
        suffix = path.suffix.lower()

        _ALLOWED = get_allowed_tool_output_extensions()
        if suffix not in _ALLOWED:
            raise ValueError(
                f"Invalid artifact format: '{path.name}' has extension '{suffix}', which is not allowed. "
                "GriidAi only accepts the following output formats: "
                "GeoParquet (.parquet) for vector data, "
                "Cloud-Optimized GeoTIFF (.tif/.tiff) for raster data, "
                "PMTiles (.pmtiles) for tile outputs, "
                "and CSV (.csv) for non-spatial tabular exports. "
                "Do NOT convert datasets to GeoJSON, Shapefile, KML, or any other GIS format — "
                "use the allowed formats above and direct the user to the Data Catalog to export."
            )

        if suffix in (".tif", ".tiff"):
            from app.services.gis.raster.conversion import is_cog, convert_to_cog
            is_valid, _, _ = is_cog(path)
            if not is_valid:
                logger.info(f"Auto-COG: Converting '{path.name}' to Cloud-Optimized GeoTIFF...")
                # Auto-convert plain GTiff -> COG inline (streaming, no OOM)
                # convert_to_cog will handle progress reporting via sdk_runtime.context
                cog_path, _ = convert_to_cog(path, is_discrete=None)
                
                # convert_to_cog with no output_dir returns a .tmp_cog file and 
                # PROACTIVELY UNLINKS the original file (path) after success.
                # We just need to rename the result back to the original canonical name.
                cog_path.rename(path)
                logger.info(f"Auto-COG: Successfully converted '{path.name}' to COG.")
                return "cog", True
            return "cog", False

        return None, False

    from app.utils.file_handling import determine_file_format

    artifacts = normalized.get("artifacts") or []
    if not isinstance(artifacts, list):
        raise ValueError("ToolResult.artifacts must be a list of artifact objects")

    artifacts, skipped_optional_artifacts = _filter_missing_optional_publish_artifacts(storage, artifacts)
    normalized["artifacts"] = artifacts

    publish_started_at = time.monotonic()
    purpose_counts, declared_size_bytes, asset_ids = _summarize_artifacts_for_publish(storage, artifacts)
    parallel_publish_ok, parallel_skip_reason, parallel_skip_details = _parallel_publish_prepared_artifacts_decision(
        storage,
        artifacts,
    )
    safe_parallel_skip_details = {
        f"parallel_skip_{key}" if key in {"artifact_count", "asset_ids", "declared_size_bytes"} else key: value
        for key, value in parallel_skip_details.items()
    }
    if artifacts:
        logger.info(
            "artifact_publish_phase_started",
            publish_artifact_count=len(artifacts),
            skipped_optional_artifact_count=skipped_optional_artifacts,
            artifact_purposes=purpose_counts,
            declared_size_bytes=declared_size_bytes,
            asset_ids=asset_ids,
        )

    def _log_publish_finished(*, mode: str, status: str = "success", error_count: int = 0) -> None:
        if not artifacts:
            return
        logger.info(
            "artifact_publish_phase_finished",
            mode=mode,
            status=status,
            publish_artifact_count=len(artifacts),
            published_artifact_count=len(normalized.get("artifacts") or []),
            artifact_purposes=purpose_counts,
            declared_size_bytes=declared_size_bytes,
            asset_ids=asset_ids,
            error_count=error_count,
            elapsed_ms=round((time.monotonic() - publish_started_at) * 1000, 2),
        )

    if parallel_publish_ok:
        try:
            normalized["artifacts"] = _publish_prepared_artifacts_concurrently(storage, artifacts)
        except Exception:
            logger.error(
                "artifact_publish_phase_failed",
                mode="parallel_prepared",
                publish_artifact_count=len(artifacts),
                artifact_purposes=purpose_counts,
                declared_size_bytes=declared_size_bytes,
                asset_ids=asset_ids,
                elapsed_ms=round((time.monotonic() - publish_started_at) * 1000, 2),
                exc_info=True,
            )
            raise
        _log_publish_finished(mode="parallel_prepared")
        return normalized
    if artifacts:
        logger.info(
            "artifact_publish_parallel_prepared_skipped",
            publish_artifact_count=len(artifacts),
            artifact_purposes=purpose_counts,
            declared_size_bytes=declared_size_bytes,
            asset_ids=asset_ids,
            reason=parallel_skip_reason,
            **safe_parallel_skip_details,
        )

    from pathlib import Path
    updated: list = []
    errors: list[str] = []
    explicit_viz_asset_ids = {
        _resolve_runtime_asset_handle(str(spec.get("asset_id")))
        for spec in artifacts
        if isinstance(spec, dict)
        and spec.get("purpose") == "viz"
        and spec.get("asset_id")
    }

    for idx, spec in enumerate(artifacts):
        label = (spec.get("label") if isinstance(spec, dict) else None) or f"artifact_{idx}"
        try:
            if not isinstance(spec, (str, dict)):
                msg = f"Artifact '{label}' must be a dict or string path"
                logger.error(msg)
                errors.append(msg)
                continue

            s = _validate_artifact_spec(storage, label, spec)
            path = s.pop("path", None)
            if not path:
                msg = f"Artifact '{label}' is missing a path field"
                logger.error(msg)
                errors.append(msg)
                continue

            purpose = str(s.get("purpose") or "data").lower()
            resolved = storage._resolve_publish_path(path)

            validated_format = None
            raster_converted = False
            if Path(path).suffix.lower() in (".tif", ".tiff"):
                validated_format, raster_converted = _validate_output_file(path)
                if raster_converted:
                    s.pop("asset_metadata", None)
                    s.pop("file_metadata", None)

            # validated_format is authoritative for rasters; fall back to content detection for others.
            format_name = validated_format or determine_file_format(resolved)

            if purpose == "data" and format_name == "geoparquet":
                asset_id = _resolve_runtime_asset_handle(str(s.get("asset_id") or uuid.uuid4()))
                if asset_id in explicit_viz_asset_ids:
                    published = storage.publish(path, **_filter_publish_kwargs({**s, "asset_id": asset_id}))
                    merged = {**s, "path": path}
                    if isinstance(published, dict):
                        merged.update(published)
                    updated.append(merged)
                else:
                    processed = _publish_vector_data_artifact(
                        storage,
                        label,
                        {**s, "path": path, "asset_id": asset_id},
                        generate_viz=True,
                    )
                    updated.extend(processed)
            else:
                # Pass declared_format explicitly so storage.publish() does not
                # re-run determine_file_format (which calls is_cog() a second time)
                # on the already-validated/converted file. Without this, a cog_validate
                # quirk on the converted file can still store "geotiff" in the DB.
                publish_kwargs = _filter_publish_kwargs(s)
                if validated_format:
                    publish_kwargs["file_format"] = validated_format
                # For agent-generated rasters, strip any asset_id to prevent silent
                # overwrites — agents have no "update column" raster use case.
                # Exception: the preprocess pipeline explicitly sets asset_id to update
                # the source asset with its COG output; honour that intent.
                if validated_format == "cog" and not s.get("asset_id"):
                    publish_kwargs.pop("asset_id", None)
                published = storage.publish(path, **publish_kwargs)
                merged = {**s, "path": path}
                if isinstance(published, dict):
                    merged.update(published)
                updated.append(merged)
        except Exception as e:
            logger.error(f"Auto-publish failed for artifact '{label}': {e}")
            errors.append(f"{label}: {e}")
            continue

    normalized["artifacts"] = updated
    if errors:
        _log_publish_finished(mode="sequential", status="failed", error_count=len(errors))
        raise RuntimeError("Artifact publishing failed: " + "; ".join(errors))
    _log_publish_finished(mode="sequential")
    return normalized


def _summarize_artifacts_for_publish(storage, artifacts: list) -> tuple[dict[str, int], int, list[str]]:
    """Return best-effort purpose counts and local file sizes for publish logs."""
    purpose_counts: dict[str, int] = {}
    asset_ids: set[str] = set()
    total_size = 0
    for spec in artifacts:
        if isinstance(spec, dict):
            purpose = str(spec.get("purpose") or "data").strip().lower() or "data"
            path_value = spec.get("path")
            if spec.get("asset_id"):
                asset_ids.add(str(spec.get("asset_id")))
        else:
            purpose = "data"
            path_value = spec
        purpose_counts[purpose] = purpose_counts.get(purpose, 0) + 1
        if not path_value:
            continue
        try:
            resolved = storage._resolve_publish_path(path_value)
            if resolved.exists() and resolved.is_file():
                total_size += resolved.stat().st_size
        except Exception:
            continue
    return purpose_counts, total_size, sorted(asset_ids)
