"""Task status and progress API endpoints."""

from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request, BackgroundTasks
from app.services.database import database_service
from app.models.session import Session
from .session import get_session_by_id
from app.core.logging import logger
from app.constants.task_status import TaskStatus, VALID_STATES
from app.schemas.tasks import TaskDetailsResponse
from app.utils.auth import verify_internal_task_update_token
from app.utils.task_messages import publish_task_state
from app.utils.task_allocation import extract_task_allocation
from uuid import UUID
from app.services.tasks.progress_plan import build_task_runtime_metadata, normalize_task_plan

router = APIRouter()


@router.get("/{task_id}", response_model=TaskDetailsResponse)
async def get_task(task_id: UUID):
    """Get a task by its internal ID."""
    task = await database_service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    from app.constants.task_status import ACTIVE_STATUSES

    if task.status in ACTIVE_STATUSES:
        from app.utils.task_cache import get_cached_task_progress, get_cached_task_plan

        cached = await get_cached_task_progress(task.id)
        if cached:
            if "message" in cached:
                task.progress_message = cached["message"]
            if "percent" in cached:
                task.progress_percent = cached["percent"]
        runtime = build_task_runtime_metadata(
            task_name=task.name,
            task_details=task.details if isinstance(task.details, dict) else None,
            plan=await get_cached_task_plan(task.id),
        )
    else:
        runtime = build_task_runtime_metadata(
            task_name=task.name,
            task_details=task.details if isinstance(task.details, dict) else None,
            plan=None,
        )

    allocation = await extract_task_allocation(task)

    return TaskDetailsResponse(
        task_id=task.id,
        name=task.name,
        display_name=runtime.get("display_name"),
        description=task.description,
        status=task.status,
        result=task.result,
        session_id=task.session_id,
        details=task.details,
        toolcall_id=task.toolcall_id,
        message=task.progress_message,
        external_id=task.external_id,
        executor=task.executor,
        allocated_cpu=allocation.get("allocated_cpu"),
        allocated_mem_mib=allocation.get("allocated_mem_mib"),
        job_name=allocation.get("job_name"),
        machine_type=allocation.get("machine_type"),
        provisioning_model=allocation.get("provisioning_model"),
        progress_message=task.progress_message,
        progress_percent=task.progress_percent,
        parent_id=task.parent_id,
        tool_type=task.tool_type or "tool",
        performance_metrics=task.performance_metrics,
        billable_duration_seconds=task.billable_duration_seconds,
        estimated_cost=float(task.estimated_cost) if task.estimated_cost is not None else None,
    )


@router.get("", response_model=List[TaskDetailsResponse])
async def get_session_tasks(
    session: Session = Depends(get_session_by_id),
    states: Optional[str] = Query(
        None, description="Comma-separated list of task states", pattern="^[A-Z_]+(,[A-Z_]+)*$"
    ),
    is_toolcall: bool = Query(True, description="Filter only tasks that are linked to a toolcall or have a parent"),
):
    """List tasks belonging to a session."""
    state_list = [s.strip().upper() for s in states.split(",")] if states else None
    if state_list:
        invalid_states = set(state_list) - VALID_STATES
        if invalid_states:
            raise HTTPException(status_code=400, detail=f"Invalid states: {invalid_states}")

    tasks = await database_service.get_session_tasks(str(session.id), states=state_list, is_toolcall=is_toolcall)

    from app.constants.task_status import ACTIVE_STATUSES
    from app.utils.task_cache import get_cached_task_progress, get_cached_task_plan

    response = []
    for t in tasks:
        if t.status in ACTIVE_STATUSES:
            cached = await get_cached_task_progress(t.id)
            if cached:
                if "message" in cached:
                    t.progress_message = cached["message"]
                if "percent" in cached:
                    t.progress_percent = cached["percent"]
        runtime = build_task_runtime_metadata(
            task_name=t.name,
            task_details=t.details if isinstance(t.details, dict) else None,
            plan=await get_cached_task_plan(t.id) if t.status in ACTIVE_STATUSES else None,
        )
        allocation = await extract_task_allocation(t)

        response.append(
            TaskDetailsResponse(
                task_id=t.id,
                name=t.name,
                display_name=runtime.get("display_name"),
                description=t.description,
                status=t.status,
                result=t.result,
                session_id=t.session_id,
                details=t.details,
                toolcall_id=t.toolcall_id,
                message=t.progress_message,
                external_id=t.external_id,
                executor=t.executor,
                allocated_cpu=allocation.get("allocated_cpu"),
                allocated_mem_mib=allocation.get("allocated_mem_mib"),
                job_name=allocation.get("job_name"),
                machine_type=allocation.get("machine_type"),
                provisioning_model=allocation.get("provisioning_model"),
                progress_message=t.progress_message,
                progress_percent=t.progress_percent,
                parent_id=t.parent_id,
                tool_type=t.tool_type or "tool",
                performance_metrics=t.performance_metrics,
                billable_duration_seconds=t.billable_duration_seconds,
                estimated_cost=float(t.estimated_cost) if t.estimated_cost is not None else None,
            )
        )

    return response


@router.post("/task-progress")
async def task_progress(
    request: Request,
    internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
):
    """Handle real-time progress updates from background workers via HTTP."""
    try:
        verify_internal_task_update_token(internal_token)
    except ValueError:
        raise HTTPException(status_code=403, detail="Forbidden")

    data = await request.json()
    task_id = data.get("task_id")
    external_id = data.get("external_id")
    message = data.get("message") or None
    percent = data.get("percent")
    status = data.get("status")
    extra_data = data.get("data")
    heartbeat = data.get("heartbeat", False)
    plan = data.get("plan")

    task = None
    if task_id:
        try:
            task = await database_service.get_task(UUID(str(task_id)))
        except ValueError:
            pass
    if not task and external_id:
        task = await database_service.get_task_by_external_id(external_id)

    if not task:
        return {"status": "ignored", "reason": "task_not_found"}

    from app.services.tasks.service import task_service

    progress_result = await task_service.record_task_progress(
        task,
        message=message,
        percent=percent,
        status=status,
        heartbeat=heartbeat,
    )
    updated_task = progress_result["task"]
    should_update_db = progress_result["should_update_db"]
    percent = progress_result["percent"]

    plan_override = None
    if isinstance(plan, dict):
        from app.utils.task_cache import cache_task_plan

        normalized_plan = normalize_task_plan(plan, task_name=task.name, task_details=task.details if isinstance(task.details, dict) else None)
        await cache_task_plan(task.id, normalized_plan)
        plan_override = {
            "total_steps": normalized_plan.get("total_steps"),
        }

    # 5. Broadcast to UI (Always, for real-time loading bars)
    # We use the raw incoming data so the UI is 100% real-time regardless of DB throttling
    session_user_id = None
    if task and task.session_id:
        try:
            session_row = await database_service.get_session(str(task.session_id))
            session_user_id = str(session_row.user_id) if session_row and session_row.user_id else None
        except Exception:
            pass  # Skip SSE publish for this heartbeat; next one will retry

    if not heartbeat and session_user_id:
        merged_override = dict(extra_data or {})
        if plan_override:
            merged_override.update(plan_override)
        # Resolve what to send: if we didn't update DB, we manually construct the state
        if not should_update_db:
            # Manually apply updates to the local object for SSE broadcast
            if message is not None:
                task.progress_message = message
            if percent is not None:
                task.progress_percent = percent
            if status:
                task.status = status
            await publish_task_state(task, override_data=merged_override or None, user_id=session_user_id)
        else:
            await publish_task_state(updated_task, override_data=merged_override or None, user_id=session_user_id)

    return {"status": "ok", "db_updated": should_update_db}


@router.post("/{task_id}/stop", response_model=TaskDetailsResponse)
async def stop_task(task_id: UUID, background_tasks: BackgroundTasks, session: Session = Depends(get_session_by_id)):
    """Stop a specific task."""
    from app.services.tasks.service import task_service
    from app.core.execution.contracts import TaskExecutionResult

    task = await database_service.get_task(task_id)

    if task and task.external_id:
        try:
            from app.core.execution import ExecutorRegistry

            executor = ExecutorRegistry.get(task.executor)
            await executor.revoke(task.external_id)
        except Exception as e:
            logger.error(f"Failed to revoke task {task_id}: {e}")

    background_tasks.add_task(
        task_service.finalize_task,
        task_id=task_id,
        status=TaskStatus.CANCELLED.value,
        result=TaskExecutionResult(
            task_id=task_id,
            status="CANCELLED",
            message="Task cancelled by user",
        ),
    )

    return TaskDetailsResponse(
        task_id=task_id,
        name=task.name if task else "Unknown",
        display_name=task.name if task else "Unknown",
        description=task.description if task else "Task cancelled",
        session_id=session.id,
        status=TaskStatus.CANCELLED.value,
        executor=task.executor if task else None,
    )


@router.post("/stop", response_model=List[TaskDetailsResponse])
async def stop_all_tasks(background_tasks: BackgroundTasks, session: Session = Depends(get_session_by_id)):
    """Stop all active tasks in a session."""
    from app.services.tasks.service import task_service
    from app.core.execution.contracts import TaskExecutionResult

    tasks = await database_service.get_session_tasks(
        str(session.id),
        states=[TaskStatus.PENDING.value, TaskStatus.PROGRESS.value],
        is_toolcall=True,
    )
    cancelled_tasks = []

    for t in tasks:
        try:
            if t.external_id:
                try:
                    from app.core.execution import ExecutorRegistry

                    executor = ExecutorRegistry.get(t.executor)
                    await executor.revoke(t.external_id)
                except Exception as e:
                    logger.error(f"Failed to revoke task {t.id}: {e}")

            background_tasks.add_task(
                task_service.finalize_task,
                task_id=t.id,
                status=TaskStatus.CANCELLED.value,
                result=TaskExecutionResult(
                    task_id=t.id,
                    status="CANCELLED",
                    message="Task cancelled by user",
                ),
            )

            cancelled_tasks.append(
                TaskDetailsResponse(
                    task_id=t.id,
                    name=t.name,
                    display_name=t.name,
                    description=t.description,
                    status=TaskStatus.CANCELLED.value,
                    session_id=t.session_id,
                    executor=t.executor,
                )
            )

        except Exception as e:
            logger.error("stop_all_tasks_failed", task_id=t.id, error=str(e), exc_info=True)

    return cancelled_tasks
