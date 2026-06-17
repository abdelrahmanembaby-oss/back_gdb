"""Tool Registry - Centralized tool loading and management.

This module handles:
- Loading tools from database code strings
- Unified execution and JSON serialization for all tools
"""

import inspect
import functools
from typing import Optional, List, Callable, Any, Annotated, Type, Dict, Tuple
from langchain_core.tools import BaseTool, StructuredTool, InjectedToolArg
from pydantic import BaseModel, Field, create_model
from sqlalchemy import select

from app.models.tool import Tool, ToolStatus
from app.services.database import database_service
from app.models.task import TaskExecutor
from app.core.execution import ExecutorRegistry
from app.core.config import settings
from app.core.logging import logger
from app.core.agents.tools.base import INTERNAL_TOOL_STORE
from app.core.agents.tools.utils import inspect_tool_signature
from app.schemas.tool import ToolSpec
import app.core.agents.tools.internal  # noqa: F401 — Ensure all internal tools are registered


def serialize_tool_output(result: Any) -> str:
    """Serialize tool output to a clean, pretty-printed JSON string.

    Handles Pydantic models (ToolResult), dicts, lists, and fallbacks to string.
    Ensures that the frontend always receives valid JSON for pretty-printing.
    """
    from pydantic import BaseModel
    from app.utils.serialization import json_dumps, json_loads

    try:
        if isinstance(result, BaseModel):
            return json_dumps(result.model_dump(), indent=2, default=str)
        if isinstance(result, (dict, list)):
            return json_dumps(result, indent=2, default=str)

        if isinstance(result, str):
            try:
                json_loads(result)
                return result
            except Exception:
                return json_dumps({"message": result}, indent=2)

        return json_dumps({"result": str(result)}, indent=2)
    except Exception as e:
        from app.utils.serialization import json_dumps as _json_dumps

        return _json_dumps({"error": "Serialization failed", "detail": str(e)}, indent=2)


async def resolve_tool_spec(name: str) -> ToolSpec:
    """The single source of truth for tool resolution.

    Checks codebase-managed tools first, then falls back to the database.
    Returns a unified ToolSpec object.
    """
    # 🚀 Step 1: Check codebase-managed internal tools registry first
    internal_entry = INTERNAL_TOOL_STORE.get(name)
    if internal_entry:
        # We now store a dict with 'spec' and 'func'
        return internal_entry["spec"]

    # 🚀 Step 2: Check Database for dynamic tools
    async with database_service.get_session_maker() as session:
        stmt = select(Tool).where(Tool.name == name, Tool.is_active, Tool.deleted_at.is_(None))
        result = await session.execute(stmt)
        tool_db = result.scalars().first()

        if not tool_db:
            raise ValueError(f"Tool '{name}' not found in registry or database")

        # Always inspect code directly for dynamic tools to ensure 100% accuracy during MVP
        auto_size_args = []
        return_type = None

        if tool_db.code:
            try:
                from app.core.execution.utils import load_dynamic_tool_from_code

                temp_func = load_dynamic_tool_from_code(tool_db.code, tool_db.function_name or "main", tool_db.name)

                # 🚀 Consolidated Type Inspection
                metadata = inspect_tool_signature(temp_func)

                auto_size_args = metadata["auto_size_args"]
                return_type = metadata["return_type"]
            except Exception as e:
                logger.error(f"Failed to inspect dynamic tool {name}: {e}")

        return ToolSpec(
            name=tool_db.name,
            display_name=tool_db.display_name,
            description=tool_db.description or "",
            type=tool_db.type or "tool",
            code=tool_db.code,
            function_name=tool_db.function_name or "main",
            is_background=tool_db.is_background,
            source=tool_db.source,
            visibility=tool_db.visibility,
            status=tool_db.status,
            auto_size_args=auto_size_args,
            return_type=return_type,
        )


def extract_schema_from_code(code: Optional[str], func_name: str, tool_name: str) -> Dict[str, Any]:
    """Extract the JSON schema from tool code (or codebase implementation) without running it."""
    if not code:
        from app.core.agents.tools.base import INTERNAL_TOOL_STORE

        entry = INTERNAL_TOOL_STORE.get(tool_name)
        if not entry:
            raise ValueError(f"Tool {tool_name} has no code and is not in internal store")
        obj = entry["func"]
    else:
        from app.core.execution.utils import load_dynamic_tool_from_code

        obj = load_dynamic_tool_from_code(code, func_name, tool_name)

    base_schema, _ = _build_base_schema(obj, tool_name)
    return base_schema.model_json_schema()


def extend_schema_with_injected_args(
    base_schema: Type[BaseModel], tool_name: str, is_background: bool = False
) -> Type[BaseModel]:
    """Extend a Pydantic schema to include session_id, toolcall_id, user_id, and llm_model as InjectedToolArg."""
    fields = {
        "session_id": (Annotated[str, InjectedToolArg], Field(default=None)),
        "toolcall_id": (Annotated[Optional[str], InjectedToolArg], Field(default=None)),
        "user_id": (Annotated[Optional[str], InjectedToolArg], Field(default=None)),
        "llm_model": (Annotated[Optional[str], InjectedToolArg], Field(default=None)),
    }

    return create_model(f"{tool_name}SchemaWithInjected", __base__=base_schema, **fields)


def _validate_asset_id_args(kwargs: dict, auto_size_args: List[str]) -> Optional[str]:
    """Return an error string if any AssetID-annotated param contains an invalid handle.

    Mirrors the dispatcher's Stage 1.5 check for inline (non-background) tools.
    Does NOT check session membership — that is a dispatcher concern only.
    """
    import uuid as _uuid

    for param in auto_size_args:
        val = kwargs.get(param)
        if val is None:
            continue
        ids = val if isinstance(val, list) else [val]
        for aid in ids:
            if not aid:
                continue
            try:
                _uuid.UUID(str(aid))
            except (ValueError, AttributeError):
                return (
                    f"Invalid asset reference for parameter '{param}': '{aid}'. "
                    "Use the current workspace reference from the table and retry."
                )
    return None


def _resolve_asset_alias_args(kwargs: dict, auto_size_args: List[str]) -> dict:
    session_id = kwargs.get("session_id")
    if not session_id:
        try:
            from app.sdk import runtime as sdk_runtime

            if sdk_runtime.context.is_initialized():
                session_id = sdk_runtime.get_session_id()
        except Exception:
            session_id = None

    if not session_id:
        return kwargs

    try:
        from app.services.assets.aliases import resolve_session_asset_handle_sync
    except Exception:
        return kwargs

    resolved = dict(kwargs)
    for param in auto_size_args:
        val = resolved.get(param)
        if val is None:
            continue
        if isinstance(val, list):
            resolved[param] = [resolve_session_asset_handle_sync(session_id, str(item)) or item for item in val]
        else:
            resolved[param] = resolve_session_asset_handle_sync(session_id, str(val)) or val
    return resolved


def _make_json_safe(func: Callable, auto_size_args: Optional[List[str]] = None) -> Callable:
    """Wraps a tool function to ensure its output is always a JSON string and args are filtered.

    If *auto_size_args* is provided, any AssetID-annotated parameter is validated
    before the function is called. An invalid asset reference returns a
    structured error ToolMessage immediately so the agent can self-correct.
    """
    # Pre-calculate signature for filtering
    sig = inspect.signature(func)
    has_var_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    _asset_params = list(auto_size_args or [])

    def filter_kwargs(kwargs: dict) -> dict:
        if has_var_kwargs:
            return kwargs
        return {k: v for k, v in kwargs.items() if k in sig.parameters}

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if _asset_params:
                kwargs = _resolve_asset_alias_args(kwargs, _asset_params)
                err = _validate_asset_id_args(kwargs, _asset_params)
                if err:
                    return serialize_tool_output({"error": err, "status": "INVALID_INPUT"})
            res = await func(*args, **filter_kwargs(kwargs))
            return serialize_tool_output(res)

        return async_wrapper
    else:

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            if _asset_params:
                kwargs = _resolve_asset_alias_args(kwargs, _asset_params)
                err = _validate_asset_id_args(kwargs, _asset_params)
                if err:
                    return serialize_tool_output({"error": err, "status": "INVALID_INPUT"})
            res = func(*args, **filter_kwargs(kwargs))
            return serialize_tool_output(res)

        return sync_wrapper


def _build_base_schema(logic: Any, name: str) -> Tuple[Type[BaseModel], Any]:
    """Resolve the Pydantic args schema and raw callable from a tool logic object."""
    if isinstance(logic, BaseTool):
        base_schema = logic.args_schema
        raw_logic = logic.func if (hasattr(logic, "func") and logic.func) else logic.coroutine
    else:
        temp_tool = StructuredTool.from_function(logic, name=name)
        base_schema = temp_tool.args_schema
        raw_logic = logic
    return base_schema, raw_logic


def _standardize_and_wrap(logic: Any, spec: ToolSpec) -> BaseTool:
    """Standardizes tool logic into a JSON-serialized StructuredTool with proper schema."""
    from app.core.execution.dispatcher import TaskDispatcher

    # 1. Resolve Base Schema
    if logic:
        base_schema, raw_logic = _build_base_schema(logic, spec.name)
    else:
        # Background tools without eager logic: Extract schema from code string
        from app.core.execution.utils import load_dynamic_tool_from_code

        temp_logic = load_dynamic_tool_from_code(spec.code, spec.function_name or "main", spec.name)
        base_schema, _ = _build_base_schema(temp_logic, spec.name)
        raw_logic = None

    # 2. Description is now managed by the model (spec.full_description)

    # 3. Handle Background Path (Orchestration)
    if spec.is_background:

        async def background_dispatcher(**kwargs):
            try:
                from uuid import UUID

                session_id = kwargs.pop("session_id", None)
                toolcall_id = kwargs.pop("toolcall_id", None)
                user_id = kwargs.pop("user_id", None)
                llm_model = kwargs.pop("llm_model", None)

                def _valid_uuid(value: Any) -> bool:
                    try:
                        UUID(str(value))
                        return True
                    except Exception:
                        return False

                if not _valid_uuid(session_id):
                    runtime_session_id = None
                    runtime_user_id = None
                    try:
                        from app.sdk import runtime as sdk_runtime

                        if sdk_runtime.context.is_initialized():
                            runtime_session_id = sdk_runtime.get_session_id()
                            runtime_user_id = sdk_runtime.get_user_id()
                    except Exception:
                        runtime_session_id = None

                    if _valid_uuid(runtime_session_id):
                        logger.warning(
                            "background_tool_session_recovered_from_runtime",
                            tool_name=spec.name,
                            received_session_id_type=type(session_id).__name__,
                        )
                        session_id = str(runtime_session_id)
                        if user_id is None and runtime_user_id is not None:
                            user_id = str(runtime_user_id)
                    else:
                        logger.error(
                            "background_tool_missing_valid_session",
                            tool_name=spec.name,
                            received_session_id_type=type(session_id).__name__,
                            has_runtime_session=runtime_session_id is not None,
                        )
                        return serialize_tool_output(
                            {
                                "error": (
                                    "Internal system error: Could not schedule "
                                    f"{spec.display_name}. Missing valid session context."
                                ),
                                "status": "error",
                            }
                        )

                from app.utils.serialization import sanitize_json_payload
                clean_kwargs = sanitize_json_payload(kwargs)
                await TaskDispatcher.dispatch(
                    session_id=session_id,
                    name=spec.name,
                    args=clean_kwargs,
                    user_id=user_id,
                    toolcall_id=toolcall_id,
                    description=spec.display_name,
                    tool_display_name=spec.display_name,
                    is_background=True,
                    llm_model=llm_model,
                )

                return serialize_tool_output(
                    {
                        "message": "Executing...",
                        "status": "submitted",
                    }
                )
            except Exception as e:
                logger.error(f"Tool Registry: Failed to dispatch background task {spec.name}: {e}", exc_info=True)
                return serialize_tool_output(
                    {
                        "error": f"Internal system error: Could not schedule {spec.display_name}. {str(e)}",
                        "status": "error",
                    }
                )

        extended_schema = extend_schema_with_injected_args(base_schema, spec.name, is_background=True)
        return StructuredTool(
            name=spec.name,
            func=None,
            coroutine=background_dispatcher,
            args_schema=extended_schema,
            description=spec.full_description,
        )

    # 4. Handle Inline Path (Direct Execution)
    json_safe_logic = _make_json_safe(raw_logic, auto_size_args=spec.auto_size_args)

    inline_tool = StructuredTool.from_function(
        func=json_safe_logic if not inspect.iscoroutinefunction(json_safe_logic) else None,
        coroutine=json_safe_logic if inspect.iscoroutinefunction(json_safe_logic) else None,
        name=spec.name,
        description=spec.full_description,
    )

    inline_tool.args_schema = extend_schema_with_injected_args(base_schema, spec.name, is_background=False)
    return inline_tool


async def load_all_tools_from_db() -> List[BaseTool]:
    """Fetch ALL approved tools from DB and convert to LangChain tools."""
    loaded_tools = []
    loaded_names: set[str] = set()

    try:
        async with database_service.get_session_maker() as session:
            statement = select(Tool).where(
                Tool.status == ToolStatus.APPROVED, Tool.is_active, Tool.deleted_at.is_(None)
            )
            result = await session.execute(statement)
            db_tools = result.scalars().all()

            for tool_model in db_tools:
                try:
                    # 1. Resolve unified specification
                    spec = await resolve_tool_spec(tool_model.name)

                    # 2. Resolve implementation logic
                    logic = None
                    if spec.source == "codebase":
                        entry = INTERNAL_TOOL_STORE.get(spec.name)
                        if not entry:
                            logger.warning(
                                "Tool Registry: Codebase tool missing from registry; skipping",
                                tool_name=spec.name,
                            )
                            continue
                        logic = entry["func"]
                    elif not spec.is_background and spec.code:
                        from app.core.execution.utils import load_dynamic_tool_from_code

                        logic = load_dynamic_tool_from_code(spec.code, spec.function_name or "main", spec.name)

                    # 3. Wrap and Standardize
                    tool_instance = _standardize_and_wrap(logic, spec)

                    # 4. Attach Metadata for Agent Routing
                    tool_instance.metadata = {
                        "is_background": spec.is_background,
                        "source": spec.source,
                        "visibility": spec.visibility,
                    }

                    if spec.visibility == "user":
                        loaded_tools.append(tool_instance)
                        loaded_names.add(spec.name)

                except Exception as e:
                    logger.error(f"Tool Registry: Failed to process tool {tool_model.name}: {e}", exc_info=True)

    except Exception as e:
        logger.error(f"Tool Registry: Failed to fetch tools from DB: {e}", exc_info=True)

    for name, entry in INTERNAL_TOOL_STORE.items():
        spec = entry["spec"]
        if name in loaded_names or spec.visibility != "user":
            continue
        try:
            tool_instance = _standardize_and_wrap(entry["func"], spec)
            tool_instance.metadata = {
                "is_background": spec.is_background,
                "source": spec.source,
                "visibility": spec.visibility,
            }
            loaded_tools.append(tool_instance)
        except Exception as e:
            logger.error(f"Tool Registry: Failed to load codebase tool {name}: {e}", exc_info=True)

    return loaded_tools


def initialize_executors() -> None:
    """Initialize and register executors at startup."""
    from app.core.execution.cloud_run_executor import CloudRunExecutor
    from app.core.execution.celery_executor import CeleryExecutor
    from app.core.execution.batch_executor import BatchExecutor

    try:
        executor = CloudRunExecutor(
            project_id=getattr(settings, "GCP_PROJECT_ID", None),
            location=getattr(settings, "GCP_REGION", "us-central1"),
        )
        ExecutorRegistry.register(TaskExecutor.CLOUD_RUN, executor)
    except Exception as e:
        logger.error(f"Failed to register CloudRunExecutor: {e}")

    try:
        batch_executor = BatchExecutor(
            project_id=getattr(settings, "GCP_PROJECT_ID", None),
            location=getattr(settings, "GCP_REGION", "us-east1"),
        )
        ExecutorRegistry.register(TaskExecutor.BATCH, batch_executor)
    except Exception as e:
        logger.error(f"Failed to register BatchExecutor: {e}")

    ExecutorRegistry.register(TaskExecutor.CELERY, CeleryExecutor())
    ExecutorRegistry.set_default(TaskExecutor.CELERY)
