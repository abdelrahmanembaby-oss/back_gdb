from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import FileResponse
from sqlalchemy import select, func, cast, Float
from typing import List
from uuid import UUID
import logging
from anyio import to_thread
from app.models.user import User
from app.models.session import Session
from app.models.task import Task
from app.models.job import Job
from app.utils.auth import require_role
from app.services.database import database_service
from app.services.llm_usage_report_service import build_hierarchical_report
from app.utils.langfuse_usage import (
    build_prompt_level_csv,
    build_range_langfuse_report,
    build_session_prompts,
    build_session_summaries,
    build_hierarchical_usage_report,


)
from app.schemas.dev import (
    LLMUsageRangeReportRequest,
    LLMUsageRangeReportResponse,
    LLMUsageSessionListRequest,
    LLMUsageSessionListResponse,
    LLMUsageSessionPromptsRequest,
    LLMUsageSessionPromptsResponse,
    JobPerformanceReportRequest,
    JobPerformanceSummary,
    PaginatedJobPerformanceResponse,
    ReportUser
)

logger = logging.getLogger(__name__)
router = APIRouter()

@router.post("/llm-usage/hierarchy")
async def get_prompt_hierarchy(
    payload: LLMUsageRangeReportRequest,
    user: User = Depends(require_role("admin", "super_admin")),
):
    try:
        data = await build_hierarchical_usage_report(payload)
        return data

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.error("hierarchy_report_failed", exc_info=True)
        raise HTTPException(
            status_code=502,
            detail="Failed to generate hierarchy report"
        )

@router.post("/llm-usage/llm_report")
async def get_llm_hierarchy(payload: LLMUsageRangeReportRequest):
    try:
        return await build_hierarchical_report(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.error("hierarchy_report_failed", exc_info=True)
        raise HTTPException(
            status_code=502,
            detail="Failed to generate hierarchy report"
        )
    

@router.post("/llm-usage/prompt-csv")
async def download_prompt_csv(
    payload: LLMUsageRangeReportRequest,
    user: User = Depends(require_role("admin", "super_admin")),
):
    try:
         file_path = await build_prompt_level_csv(payload)
         return FileResponse(
            path=file_path,
            filename="llm_prompt_usage.csv",
            media_type="text/csv",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        logger.error("prompt_csv_failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to generate CSV")


@router.post("/llm-usage/range-report", response_model=LLMUsageRangeReportResponse)
async def get_llm_usage_range_report(
    payload: LLMUsageRangeReportRequest, user: User = Depends(require_role("admin", "super_admin"))
):
    """Return usage report."""
    if payload.include_prompts and payload.user_id is None:
        raise HTTPException(status_code=400, detail="user_id is required when include_prompts is true")
    try:
        return await to_thread.run_sync(build_range_langfuse_report, payload)
    except Exception as exc:
        logger.error("llm_usage_range_report_failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch Langfuse data") from exc


@router.post("/llm-usage/sessions", response_model=LLMUsageSessionListResponse)
async def get_llm_usage_sessions(
    payload: LLMUsageSessionListRequest, user: User = Depends(require_role("admin", "super_admin"))
):
    """Return session-level usage summaries."""
    try:
        response = await to_thread.run_sync(build_session_summaries, payload)
        session_ids = [UUID(item.session_id) for item in response.items]
        if session_ids:
            async with database_service.get_session_maker() as session:
                result = await session.execute(select(Session.id, Session.name).where(Session.id.in_(session_ids)))
                name_by_id = {str(row[0]): row[1] for row in result.all()}
            for item in response.items:
                session_name = name_by_id.get(item.session_id)
                if session_name:
                    item.session_name = session_name
                    item.session_exists = True
                else:
                    item.session_exists = False
        return response
    except Exception as exc:
        logger.error("llm_usage_sessions_failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch Langfuse data") from exc


@router.post("/llm-usage/session-prompts", response_model=LLMUsageSessionPromptsResponse)
async def get_llm_usage_session_prompts(
    payload: LLMUsageSessionPromptsRequest, user: User = Depends(require_role("admin", "super_admin"))
):
    """Return prompt-level usage for a session."""
    try:
        return await to_thread.run_sync(build_session_prompts, payload)
    except Exception as exc:
        logger.error("llm_usage_session_prompts_failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch Langfuse data") from exc


@router.post("/reports/performance", response_model=PaginatedJobPerformanceResponse)
async def get_job_performance_report(
    payload: JobPerformanceReportRequest,
    user: User = Depends(require_role("admin", "super_admin")),
):
    """Generate a resource utilization and performance report for background tasks."""
    from app.models.session import Session as UserSession
    from app.models.user import User as PlatformUser
    from app.models.tool import Tool as ToolModel
    from app.core.agents.tools.base import INTERNAL_TOOL_STORE

    async with database_service.get_session_maker() as session:
        def _apply_report_filters(stmt):
            stmt = stmt.where(Task.created_at >= payload.start_date)
            stmt = stmt.where(Task.created_at <= payload.end_date)

            if payload.parent_id is not None:
                stmt = stmt.where(Task.parent_id == payload.parent_id)
            else:
                stmt = stmt.where(Task.parent_id.is_(None))

            if payload.status:
                stmt = stmt.where(Task.status == payload.status)

            if payload.job_id:
                stmt = stmt.where(Task.job_id == payload.job_id)

            if payload.search:
                s = payload.search.strip()
                if s.isdigit():
                    stmt = stmt.where(Task.id == int(s))
                else:
                    sl = s.lower()
                    parts = sl.split(None, 1)
                    if len(parts) == 2:
                        name_match = (
                            func.lower(PlatformUser.first_name).like(f"%{parts[0]}%")
                            & func.lower(PlatformUser.last_name).like(f"%{parts[1]}%")
                        )
                    else:
                        name_match = (
                            func.lower(PlatformUser.first_name).like(f"%{sl}%")
                            | func.lower(PlatformUser.last_name).like(f"%{sl}%")
                        )
                    stmt = stmt.where(
                        func.lower(Task.name).like(f"%{sl}%")
                        | func.lower(PlatformUser.email).like(f"%{sl}%")
                        | name_match
                    )

            return stmt

        # Scope child aggregation to the same date window to avoid full-table scan
        child_agg_stmt = (
            select(
                Task.parent_id,
                func.count(Task.id).label("count"),
                func.sum(func.coalesce(Task.estimated_cost, 0)).label("subtask_cost")
            )
            .where(
                Task.parent_id.is_not(None),
                Task.created_at >= payload.start_date,
                Task.created_at <= payload.end_date,
            )
            .group_by(Task.parent_id)
        ).subquery()

        stmt = (
            select(
                Task,
                Job,
                PlatformUser,
                func.coalesce(child_agg_stmt.c.count, 0).label("child_count"),
                func.coalesce(child_agg_stmt.c.subtask_cost, 0).label("total_subtask_cost")
            )
            .join(UserSession, Task.session_id == UserSession.id)
            .join(PlatformUser, UserSession.user_id == PlatformUser.id)
            .outerjoin(Job, Task.job_id == Job.id)
            .outerjoin(child_agg_stmt, Task.id == child_agg_stmt.c.parent_id)
        )
        stmt = _apply_report_filters(stmt)

        summary_scope = _apply_report_filters(
            select(
                Task.id.label("task_id"),
                Task.status.label("status"),
                Job.cpu.label("allocated_cpu"),
                Job.memory_mib.label("allocated_mem_mib"),
                cast(Task.performance_metrics["cpu_avg"].astext, Float).label("cpu_avg"),
                cast(Task.performance_metrics["mem_avg_mib"].astext, Float).label("mem_avg_mib"),
            )
            .select_from(Task)
            .join(UserSession, Task.session_id == UserSession.id)
            .join(PlatformUser, UserSession.user_id == PlatformUser.id)
            .outerjoin(Job, Task.job_id == Job.id)
        ).subquery()

        summary_stmt = select(
            func.count(summary_scope.c.task_id).label("total_executions"),
            func.avg(
                summary_scope.c.cpu_avg / summary_scope.c.allocated_cpu
            ).filter(
                summary_scope.c.cpu_avg.is_not(None),
                summary_scope.c.allocated_cpu.is_not(None),
                summary_scope.c.allocated_cpu > 0,
            ).label("avg_cpu_efficiency"),
            func.avg(
                (summary_scope.c.mem_avg_mib / summary_scope.c.allocated_mem_mib) * 100.0
            ).filter(
                summary_scope.c.mem_avg_mib.is_not(None),
                summary_scope.c.allocated_mem_mib.is_not(None),
                summary_scope.c.allocated_mem_mib > 0,
            ).label("avg_ram_efficiency"),
            (
                func.count().filter(summary_scope.c.status == "SUCCESS") * 100.0
                / func.nullif(func.count(summary_scope.c.task_id), 0)
            ).label("success_rate"),
        )
        summary_row = (await session.execute(summary_stmt)).one()
        summary = JobPerformanceSummary(
            total_executions=int(summary_row.total_executions or 0),
            avg_cpu_efficiency=float(summary_row.avg_cpu_efficiency) if summary_row.avg_cpu_efficiency is not None else None,
            avg_ram_efficiency=float(summary_row.avg_ram_efficiency) if summary_row.avg_ram_efficiency is not None else None,
            success_rate=float(summary_row.success_rate) if summary_row.success_rate is not None else None,
        )

        stmt = stmt.order_by(Task.created_at.desc())

        if payload.cursor is not None:
            # Cursor mode: keyset pagination — no total count needed
            stmt = stmt.where(Task.id < payload.cursor).limit(payload.page_size)
            result = await session.execute(stmt)
            rows = result.all()
            total = 0
        else:
            # Offset mode: single query with window function for count + data
            stmt_with_count = stmt.add_columns(func.count().over().label("_total_count"))
            offset = (payload.page - 1) * payload.page_size
            stmt_with_count = stmt_with_count.offset(offset).limit(payload.page_size)
            result = await session.execute(stmt_with_count)
            rows = result.all()
            total = int(rows[0][-1]) if rows else 0

        # Batch-prefetch tool descriptions: check in-memory registry first,
        # then one DB query for any remaining names
        distinct_names = {row[0].name for row in rows}
        tool_desc_cache: dict = {}
        db_lookup_names = []
        for name in distinct_names:
            entry = INTERNAL_TOOL_STORE.get(name)
            if entry:
                tool_desc_cache[name] = entry["spec"].description
            else:
                db_lookup_names.append(name)

        if db_lookup_names:
            tool_rows = await session.execute(
                select(ToolModel.name, ToolModel.description).where(
                    ToolModel.name.in_(db_lookup_names),
                    ToolModel.is_active.is_(True),
                    ToolModel.deleted_at.is_(None),
                )
            )
            for t_name, t_desc in tool_rows.all():
                tool_desc_cache[t_name] = t_desc

        from app.schemas.dev import JobPerformanceReportItem, JobPerformanceTaskInput

        report_items = []
        for row in rows:
            task, job, platform_user, child_count, total_subtask_cost = row[0], row[1], row[2], row[3], row[4]

            tool_desc = tool_desc_cache.get(task.name)

            report_user = None
            if platform_user:
                report_user = ReportUser(
                    id=platform_user.id,
                    full_name=f"{platform_user.first_name} {platform_user.last_name or ''}".strip(),
                    email=platform_user.email
                )

            duration = task.billable_duration_seconds
            if not duration and task.created_at and task.updated_at:
                duration = (task.updated_at - task.created_at).total_seconds()

            duration = max(0.0, duration or 60)
            metrics = task.performance_metrics or {}
            performance_metrics = None
            io_metrics = None
            if metrics:
                perf_subset = {
                    key: metrics.get(key)
                    for key in ("cpu_min", "cpu_max", "cpu_avg", "mem_min_mib", "mem_max_mib", "mem_avg_mib")
                    if metrics.get(key) is not None
                }
                io_subset = {
                    key: metrics.get(key)
                    for key in ("inputs", "outputs", "bytes_processed", "files_processed")
                    if metrics.get(key) is not None
                }
                performance_metrics = perf_subset or None
                io_metrics = io_subset or None

            cpu_eff = None
            if job and job.cpu > 0:
                cpu_avg = metrics.get("cpu_avg")
                if cpu_avg is not None:
                    cpu_eff = cpu_avg / job.cpu

            mem_eff = None
            mem_avg_mib = metrics.get("mem_avg_mib")
            if job and mem_avg_mib is not None and job.memory_mib > 0:
                mem_eff = (mem_avg_mib / job.memory_mib) * 100.0

            error = None
            error_details = None
            if task.status == "FAILURE" and task.result:
                error = task.result.get("message") or task.result.get("error")
                nested = task.result.get("error_details") or {}
                _nested_keys = ("error_type", "phase", "exit_code", "signal", "oom_suspected", "diagnostic_tags")
                candidate = {k: nested[k] for k in _nested_keys if nested.get(k) is not None}
                if candidate:
                    error_details = candidate

            task_cost = float(task.estimated_cost) if task.estimated_cost is not None else 0.0
            total_tree_cost = task_cost + float(total_subtask_cost)

            task_message = None
            if isinstance(task.result, dict):
                task_message = task.result.get("message") or task.result.get("error")
            if not task_message:
                task_message = task.progress_message

            intent = task.description
            if task.name == "run_python" and task.details and "args" in task.details:
                intent = task.details["args"].get("description") or intent

            task_input = None
            if task.details and "args" in task.details:
                task_input = JobPerformanceTaskInput(
                    name=task.name,
                    args=task.details.get("args") or {}
                )

            report_items.append(
                JobPerformanceReportItem(
                    task_id=task.id,
                    parent_id=task.parent_id,
                    session_id=str(task.session_id) if task.session_id else None,
                    external_id=task.external_id,
                    job_identifier=job.identifier if job else None,
                    executor=job.executor if job else task.executor,
                    tool_name=task.name,
                    intent=intent,
                    tool_description=tool_desc,
                    status=task.status,
                    failure_code=task.failure_code,
                    trace_id=task.trace_id,
                    duration_seconds=duration,
                    user=report_user,
                    child_count=child_count,
                    total_tree_cost=total_tree_cost,
                    escalated_from_id=task.escalated_from_id,
                    tier_name=job.name if job else "Shared worker",
                    allocated_cpu=job.cpu if job else 0.0,
                    allocated_mem_mib=float(job.memory_mib) if job else 0.0,
                    cpu_efficiency=cpu_eff,
                    mem_efficiency=mem_eff,
                    performance_metrics=performance_metrics,
                    io_metrics=io_metrics,
                    task_input=task_input,
                    task_message=task_message,
                    task_result=task.result,
                    estimated_cost=task_cost,
                    error_message=error,
                    error_details=error_details,
                    created_at=task.created_at,
                )
            )

        next_cursor = report_items[-1].task_id if report_items and len(report_items) == payload.page_size else None

        return PaginatedJobPerformanceResponse(
            items=report_items,
            total=total,
            page=payload.page,
            page_size=payload.page_size,
            pages=(total + payload.page_size - 1) // payload.page_size if total else None,
            next_cursor=next_cursor,
            summary=summary,
        )














