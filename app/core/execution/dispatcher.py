"""TaskDispatcher - Centralized service for dispatching tasks.

This module unifies the logic for:
1. Creating a Task record in the DB
2. Publishing the initial PENDING state (SSE)
3. Building the TaskPayload
4. Routing to the correct Executor (Cloud Run, Inline, etc.)

It is used by both the Tool Registry (Agent Tools) and Internal Tasks (System Jobs).
"""

import uuid
from typing import Any, Dict, Optional
from uuid import UUID

from app.services.database import database_service
from app.models.task import Task, TaskExecutor
from .payload import TaskPayload, TaskExecutionContext, TaskConfig
from .base import ExecutorRegistry
from .workspace import resolve_task_workspace_path
from app.core.config import settings
from app.core.logging import logger
from app.constants.task_status import TaskStatus
from app.utils.task_messages import publish_task_state
from .tier_orchestrator import TierOrchestrator
from app.services.tasks.discovery import discovery_service
from app.services.assets.aliases import list_session_asset_alias_rows, resolve_session_asset_alias
from app.core.execution.diagnostics import exception_error_details
from app.utils.serialization import sanitize_json_payload

TOOL_EXECUTOR_OVERRIDES = {
    "query_dataset": "celery",
}


def _is_valid_uuid(v: Any) -> bool:
    try:
        UUID(str(v))
        return True
    except Exception:
        return False


class TaskDispatcher:
    """Centralized entry point for task dispatching."""

    @staticmethod
    async def dispatch(
        session_id: str,
        name: str,
        args: Dict[str, Any] = None,
        user_id: Optional[UUID] = None,
        toolcall_id: Optional[str] = None,
        description: Optional[str] = None,
        tool_display_name: Optional[str] = None,
        executor_type: Optional[TaskExecutor | str] = None,
        timeout_seconds: Optional[int] = None,
        is_background: bool = True,
        job_id: Optional[int] = None,
        job_name: Optional[str] = None,
        machine_type: Optional[str] = None,
        parent_task_id: Optional[UUID] = None,
        retry_count: int = 0,
        escalated_from_id: Optional[UUID] = None,
        footprint_overrides: Dict[str, Any] = None,
        code_override: Optional[str] = None,
        function_name_override: Optional[str] = None,
        llm_model: Optional[str] = None,
        **kwargs,
    ) -> Task:
        """Dispatch a task through the full pipeline: resolve → orchestrate → persist → execute."""
        args = args or {}
        footprint_overrides = footprint_overrides or {}
        session_uuid = UUID(str(session_id))
        if user_id is not None and not isinstance(user_id, UUID):
            user_id = UUID(str(user_id))

        # --- Stage 1: Session validation and tool resolution ---
        if user_id is not None:
            async with database_service.get_session_maker() as _db:
                from sqlalchemy import select
                from app.models.session import Session as _Session
                stmt = select(_Session).where(_Session.id == session_uuid)
                res = await _db.execute(stmt)
                _session_row = res.scalars().first()
                if _session_row is None:
                    raise ValueError(f"Session '{session_id}' not found")
                if _session_row.user_id != user_id:
                    raise PermissionError(
                        f"User {user_id} is not authorized to dispatch tasks in session '{session_id}'"
                    )

        from app.core.tool_registry import resolve_tool_spec
        from app.services.assets.service import get_session_asset_ids
        spec = await resolve_tool_spec(name)
        final_func = function_name_override or spec.function_name
        final_display = tool_display_name or spec.display_name
        final_tool_type = spec.type
        session_asset_ids = await get_session_asset_ids(session_id)

        alias_rows = await list_session_asset_alias_rows(session_id)
        alias_map: dict[str, str] = {row["alias"]: row["asset_id"] for row in alias_rows}
        # Auto-discovery still only applies to run_python.
        if name == "run_python":
            code_to_scan = code_override or args.get("code", "")
            if code_to_scan:
                inferred = discovery_service.infer_asset_ids(
                    code=code_to_scan,
                    session_asset_ids=session_asset_ids,
                    declared_ids=args.get("asset_ids") or [],
                    alias_map=alias_map,
                )
                if inferred:
                    args["asset_ids"] = inferred
                    logger.info(f"Dispatcher: Enriched {name} task with {len(inferred)} inferred asset_ids")

        # --- Stage 1.5: AssetID existence validation ---
        # Validate all AssetID-annotated parameters before DB record creation or
        # hardware sizing. Catches invalid and deleted/missing asset references early.
        session_asset_id_set = set(session_asset_ids)
        validation_params = list(spec.auto_size_args)
        if name == "run_python" and "asset_ids" not in validation_params:
            validation_params.append("asset_ids")

        for param in validation_params:
            val = args.get(param)
            if val is None:
                continue
            if isinstance(val, list):
                resolved_vals = []
                for item in val:
                    resolved_vals.append(await resolve_session_asset_alias(session_id, str(item)) or item)
                args[param] = resolved_vals
            else:
                args[param] = await resolve_session_asset_alias(session_id, str(val)) or val

        for param in validation_params:
            val = args.get(param)
            if val is None:
                continue
            ids_to_check = val if isinstance(val, list) else [val]
            for aid in ids_to_check:
                if not aid:
                    continue
                if not _is_valid_uuid(aid):
                    raise ValueError(
                        f"Invalid asset reference for '{param}': '{aid}'. "
                        "Use the asset_alias from the workspace table."
                    )
                if str(aid) not in session_asset_id_set:
                    raise ValueError(
                        f"Asset '{aid}' (parameter '{param}') not found or has been deleted. "
                        "Please verify the asset exists in your workspace."
                    )

        # --- Stage 2: Hardware sizing and executor selection ---
        final_executor_type = executor_type
        if not final_executor_type:
            final_executor_type = TaskExecutor.CELERY if settings.is_development else TaskExecutor.CLOUD_RUN

        if isinstance(final_executor_type, str):
            final_executor_type = TaskExecutor(final_executor_type)

        override = TOOL_EXECUTOR_OVERRIDES.get(name)
        if override:
            try:
                final_executor_type = TaskExecutor(override)
                logger.info(f"Dispatcher: Tool override executor → {final_executor_type} for {name}")
            except ValueError:
                logger.warning(f"Dispatcher: Invalid executor override '{override}' for tool {name}")

        skip_tier_resolution = name in TOOL_EXECUTOR_OVERRIDES and final_executor_type == TaskExecutor.CELERY
        if skip_tier_resolution:
            logger.debug(f"Dispatcher: Tool {name} is pinned to Celery; skipping hardware tier resolution.")
            job_config = None
        else:
            from app.services.tasks.jobs import get_active_jobs
            available_jobs = await get_active_jobs()
            job_config = await TierOrchestrator.resolve_task_tier(
                task_name=name,
                args=args,
                available_jobs=available_jobs,
                spec=spec,
                job_id=job_id,
                job_name=job_name,
                footprint_overrides=footprint_overrides,
            )
            if not executor_type and job_config and job_config.executor:
                try:
                    final_executor_type = TaskExecutor(job_config.executor)
                    logger.info(f"Dispatcher: Using tier-specific executor: {final_executor_type}")
                except ValueError:
                    logger.warning(f"Dispatcher: Tier '{job_config.name}' has invalid executor '{job_config.executor}'. Falling back.")

        if (settings.is_development
                and settings.execution.force_celery_executor
                and final_executor_type in [TaskExecutor.CLOUD_RUN, TaskExecutor.BATCH]):
            logger.info(f"Dispatcher: [FORCE_CELERY] Redirecting {final_executor_type} execution to local Celery")
            final_executor_type = TaskExecutor.CELERY

        final_timeout = timeout_seconds or (job_config.config.get("timeout") if job_config and job_config.config else None) or getattr(settings, "CODE_EXECUTION_TIMEOUT", 300)
        final_machine_type = machine_type or (job_config.identifier if job_config and job_config.executor == "batch" else None) or (job_config.config.get("machine_type") if job_config and job_config.config else None)
        final_provisioning = (job_config.config.get("provisioning_model") if job_config and job_config.config else None) or "STANDARD"

        base_ssd = job_config.ssd_count if job_config else 0

        config = TaskConfig(
            timeout_seconds=final_timeout,
            executor_type=final_executor_type.value,
            machine_type=final_machine_type,
            provisioning_model=final_provisioning,
            cpu_count=job_config.cpu if job_config else 2,
            memory_mib=job_config.memory_mib if job_config else 4096,
            ssd_count=base_ssd,
            tier_name=job_config.name if job_config else None,
        )

        # --- Stage 3: Database record creation ---
        from app.core.context import get_trace_id, generate_trace_id
        external_id = str(uuid.uuid4())
        trace_id = get_trace_id() or generate_trace_id()

        task = await database_service.create_task(
            external_id=external_id,
            name=name,
            session_id=session_id,
            description=description or tool_display_name or name,
            toolcall_id=toolcall_id,
            executor=final_executor_type.value,
            details={
                "args": args,
                "retry_count": retry_count,
                "escalated_from_id": escalated_from_id,
                "llm_model": llm_model,
                "tool_display_name": final_display,
            },
            trace_id=trace_id,
            job_id=job_config.id if job_config else None,
            parent_id=parent_task_id,
            escalated_from_id=escalated_from_id,
            tool_type=final_tool_type,
        )

        # Notify frontend immediately — task exists in PENDING state.
        # Best-effort: an SSE failure must not abort a valid dispatch.
        try:
            await publish_task_state(task, user_id=str(user_id) if user_id else None)
        except Exception as sse_err:
            logger.warning(f"Dispatcher: Failed to publish initial PENDING state for task {task.id}: {sse_err}")

        # --- Stage 4: Payload construction and execution delivery ---
        # The entire stage is wrapped so any failure (payload build, executor
        # dispatch, external-id update) marks the task FAILURE and notifies
        # the frontend instead of leaving it stuck in PENDING.
        try:
            workspace_path = str(
                resolve_task_workspace_path(
                    session_id=session_id,
                    task_id=str(task.id),
                    executor_type=final_executor_type,
                    ssd_count=getattr(config, "ssd_count", 0) or 0,
                ).resolve()
            )
            context = TaskExecutionContext(
                task_id=str(task.id),
                parent_task_id=str(parent_task_id) if parent_task_id else None,
                external_id=external_id,
                session_id=session_id,
                toolcall_id=toolcall_id,
                user_id=str(user_id) if user_id else None,
                workspace_path=workspace_path,
                is_background=is_background,
                trace_id=trace_id,
                asset_aliases=alias_map,
            )

            clean_args = {k: v for k, v in args.items() if k not in ("session_id", "toolcall_id", "user_id", "compute")}
            payload = TaskPayload(
                function_name=final_func,
                args=sanitize_json_payload(clean_args),
                context=context,
                config=config,
                code=code_override,
                tool_name=name,
                tool_display_name=final_display,
                source="inline_code" if code_override else spec.source,
            )

            executor = ExecutorRegistry.get(final_executor_type)
            launched_external_id: str | None = None
            real_external_id = await executor.send(payload.to_json())
            launched_external_id = real_external_id or external_id
            if real_external_id and real_external_id != external_id:
                task = await database_service.update_task(task_id=task.id, external_id=real_external_id)
        except Exception as e:
            logger.error(f"Dispatcher: dispatch failed for task {task.id}: {e}")
            try:
                if launched_external_id:
                    executor = ExecutorRegistry.get(final_executor_type)
                    await executor.revoke(launched_external_id)
            except Exception as revoke_err:
                logger.warning(
                    f"Dispatcher: failed to cancel launched executor job for task {task.id}: {revoke_err}"
                )
            try:
                updated_task = await database_service.update_task(
                    task_id=task.id,
                    status=TaskStatus.FAILURE.value,
                    result=exception_error_details(e, phase="dispatcher"),
                    progress_message=f"Failed to start: {str(e)}",
                )
                from app.utils.task_cache import clear_cached_task_state
                await clear_cached_task_state(task.id)
                await publish_task_state(updated_task, user_id=str(user_id) if user_id else None)
            except Exception as cleanup_err:
                logger.error(f"Dispatcher: cleanup after dispatch failure also failed for task {task.id}: {cleanup_err}")
            raise e

        return task
