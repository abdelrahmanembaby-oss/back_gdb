"""TaskService - High-level API for task management and orchestration.

Centralized service for managing the lifecycle and finalization of tasks.
Effective replacement for the legacy internal.py. Provides a clean,
SDK-like interface for the API layer to trigger platform tasks.
"""

from datetime import datetime, timezone
import json
from typing import Optional, Any, Dict
from uuid import UUID
import sqlalchemy as sa
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.logging import logger
from app.services.database import database_service
from app.models.task import Task
from app.models.session import Session
from app.models.files import Asset, AssetStatus, AssetFile, AssetFileStatus
from app.constants.task_status import TaskStatus, ACTIVE_STATUSES
from app.events import publish_event, EventEnvelope, EventType
from app.utils.task_messages import build_terminal_task_notice, publish_task_state
from app.core.execution.contracts import TaskExecutionResult
from langchain_core.messages import HumanMessage
from app.core.execution.dispatcher import TaskDispatcher
from app.utils.task_cache import cache_task_progress, get_cached_task_progress, clear_cached_task_state
from app.utils.serialization import cap_task_payload, TASK_PAYLOAD_MAX_CHARS
from app.constants.tasks import MAX_AUTO_ESCALATION_ATTEMPTS

class TaskService:
    """Centralized service for managing the lifecycle and finalization of tasks."""

    @staticmethod
    async def dispatch_root_task(
        name: str,
        session_id: str,
        user_id: Optional[UUID] = None,
        description: Optional[str] = None,
        args: Dict[str, Any] = None,
        footprint_overrides: Optional[Dict[str, Any]] = None,
        executor_type: Optional[str] = None,
        machine_type: Optional[str] = None,
    ) -> str:
        """Dispatch a task initiated by the platform (e.g. after upload).

        Provides a consistent entry point for API-triggered workflows.
        Tier selection is handled automatically by TASK_PROFILES defaults.
        """
        # 1. Call the industrialized Dispatcher
        task = await TaskDispatcher.dispatch(
            session_id=session_id,
            name=name,
            args=args or {},
            user_id=user_id,
            description=description,
            footprint_overrides=footprint_overrides,
            executor_type=executor_type,
            machine_type=machine_type,
            is_background=True
        )

        return str(task.id)

    async def record_task_progress(
        self,
        task: Task,
        *,
        message: Optional[str],
        percent: Optional[float],
        status: Optional[str],
        heartbeat: bool,
    ) -> Dict[str, Any]:
        """Single-writer entrypoint for progress updates.

        Progress is always cached in Redis; DB updates are throttled and centralized here.
        """
        cached = await get_cached_task_progress(task.id)
        cached_percent = cached.get("percent")

        if percent is not None and cached_percent is not None:
            if percent < cached_percent and percent < 100.0:
                percent = None

        await cache_task_progress(task.id, message, percent, heartbeat=heartbeat)

        should_update_db = False
        current_time = datetime.now(timezone.utc)

        if status and status != task.status:
            should_update_db = True

        last_update = task.updated_at.replace(tzinfo=timezone.utc) if task.updated_at and task.updated_at.tzinfo is None else task.updated_at
        if last_update is None or (current_time - last_update).total_seconds() > 15:
            should_update_db = True

        updated_task = task
        if should_update_db:
            update_kwargs = {}
            if status:
                update_kwargs["status"] = status
            if message is not None:
                update_kwargs["progress_message"] = message
            if percent is not None:
                update_kwargs["progress_percent"] = percent
            if not update_kwargs and heartbeat:
                # Pure heartbeat — pass a benign no-op so update_task runs and touches updated_at
                update_kwargs["progress_message"] = task.progress_message
            if update_kwargs:
                updated_task = await database_service.update_task(task_id=task.id, **update_kwargs)

        return {
            "task": updated_task,
            "should_update_db": should_update_db,
            "percent": percent,
        }

    async def finalize_task(
        self,
        task_id: UUID,
        status: str,
        result: TaskExecutionResult,
        display_message: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Finalizes a task, handles side effects (artifacts), and notifies the agent.

        This method is the single source of truth for finishing a task. It does NOT
        require BackgroundTasks, making it safe for use in both API and Celery.
        """
        async with database_service.get_session_maker() as db:
            try:
                # 1. Fetch Task and Session
                stmt = select(Task).where(Task.id == task_id).options(selectinload(Task.session))
                res = await db.execute(stmt)
                task = res.scalars().first()

                if not task:
                    logger.error("task_not_found", task_id=task_id)
                    return {"status": "error", "detail": "Task not found"}

                if task.status == TaskStatus.CANCELLED.value:
                    logger.info(f"[finalize_task] task {task_id} already cancelled — ignoring late result")
                    return {"status": "ok", "task_id": str(task_id)}

                session = task.session
                if not session:
                    logger.error("session_not_found", session_id=task.session_id)
                    return {"status": "error", "detail": "Session not found"}
                # 2. Process Side Effects (Asset Evolution / Generated Files)
                synced_assets: list[tuple[Asset, bool]] = []
                if result.artifacts:
                    from app.services.assets.manifest import PartialSyncError, sync_artifacts
                    try:
                        synced_assets = await sync_artifacts(
                            session_id=str(session.id),
                            user_id=session.user_id,
                            artifacts=result.artifacts,
                            task_id=task_id,
                        )
                    except PartialSyncError as partial_err:
                        synced_assets = partial_err.synced
                        status = TaskStatus.FAILURE.value
                        if isinstance(result.payload, dict):
                            result.payload["artifact_errors"] = partial_err.errors
                        logger.error(
                            f"[finalize_task] partial artifact sync for task {task.id}: {partial_err.errors}"
                        )

                # 3. Update Task Record
                task.status = status
                _RESULT_STRIP = {
                    "status", "failure_code", "io_metrics", "resources",
                    "task_id", "external_id", "session_id", "name", "toolcall_id",
                    "artifacts",
                }
                raw = result.model_dump() if hasattr(result, "model_dump") else dict(result)
                task_result = {k: v for k, v in raw.items() if k not in _RESULT_STRIP}
                if "payload" in task_result:
                    capped = cap_task_payload(task_result["payload"], max_chars=TASK_PAYLOAD_MAX_CHARS)
                    if capped is not task_result["payload"]:
                        logger.warning(
                            f"[finalize_task] payload truncated for task {task.id} "
                            f"(tool={task.name}, original_chars={capped.get('original_size_chars')})"
                        )
                    task_result["payload"] = capped
                task.result = task_result
                task.progress_message = display_message or ("Task completed" if status == TaskStatus.SUCCESS.value else "Task failed")
                task.progress_percent = 100.0 if status == TaskStatus.SUCCESS.value else None
                task.finished_at = datetime.now(timezone.utc)
                task.updated_at = datetime.now(timezone.utc)
                
                if hasattr(result, "failure_code") and result.failure_code:
                    task.failure_code = result.failure_code
                elif getattr(result, "error_details", None) and result.error_details.get("oom_suspected"):
                    task.failure_code = "OOM"

                # 3.5 Save Performance & Utilization Data (Consolidated JSONB)
                metrics = {}
                if result.io_metrics:
                    metrics.update({
                        "inputs": result.io_metrics.get("inputs") or [],
                        "outputs": result.io_metrics.get("outputs") or [],
                        "bytes_processed": result.io_metrics.get("total_bytes"),
                        "files_processed": result.io_metrics.get("file_count")
                    })

                if result.resources:
                    res_metrics = result.resources
                    metrics.update({
                        "cpu_min": res_metrics.cpu_min,
                        "cpu_max": res_metrics.cpu_max,
                        "cpu_avg": res_metrics.cpu_avg,
                        "mem_min_mib": res_metrics.mem_min_mib,
                        "mem_max_mib": res_metrics.mem_max_mib,
                        "mem_avg_mib": res_metrics.mem_avg_mib
                    })
                
                if metrics:
                    task.performance_metrics = metrics

                # 4. Programmatic Hooks
                if task.name == "export_asset":
                    export_id = (task.details or {}).get("args", {}).get("export_id")
                    if export_id:
                        from app.services.exports.service import export_service
                        if status == TaskStatus.SUCCESS.value:
                            payload = (task.result or {}).get("payload") or {}
                            storage_path = payload.get("storage_path")
                            size_bytes = payload.get("size_bytes")
                            if storage_path:
                                try:
                                    from uuid import UUID as _UUID
                                    await export_service.mark_ready(
                                        db,
                                        export_id=_UUID(export_id),
                                        storage_path=storage_path,
                                        size_bytes=size_bytes,
                                    )
                                except Exception as _e:
                                    logger.warning(f"export_asset hook: could not mark export {export_id} ready: {_e}")
                            else:
                                logger.warning(f"export_asset hook: SUCCESS but no storage_path in payload for export {export_id}")
                        elif status == TaskStatus.FAILURE.value:
                            try:
                                await export_service.mark_failed(db, export_id=export_id)
                            except Exception as _e:
                                logger.warning(f"export_asset hook: could not mark export {export_id} failed: {_e}")
                        elif status == TaskStatus.CANCELLED.value:
                            try:
                                await export_service.mark_cancelled(db, export_id=export_id)
                            except Exception as _e:
                                logger.warning(f"export_asset hook: could not mark export {export_id} cancelled: {_e}")

                if task.name == "preprocess_asset":
                    asset_id = task.details.get("args", {}).get("asset_id")
                    if asset_id and status == TaskStatus.SUCCESS.value:
                        # Asset is now ready for use by the Agent
                        from app.services.assets.service import asset_service
                        asset_uuid = UUID(asset_id)
                        asset = await asset_service.update_status(
                            asset_uuid,
                            AssetStatus.READY,
                            db,
                            metadata={},
                        )
                        purged = await asset_service.consume_and_clear_originals(
                            db,
                            root_asset_id=asset_uuid,
                            task_id=task_id,
                        )
                        if purged:
                            logger.info(f"ConsumeAndClear: Purged {purged} originals for asset {asset_id}")

                # Industrial Cost Estimator
                if task.job_id:
                    from app.models.job import Job
                    job = await db.get(Job, task.job_id)
                    if job:
                        duration = task.billable_duration_seconds
                        if not duration and task.created_at:
                            duration = (task.updated_at - task.created_at).total_seconds()
                        #  Minimum billing duration = 60 seconds
                        if duration:
                             duration = max(duration, 60)
                        if duration:
                            task.billable_duration_seconds = max(task.billable_duration_seconds or 0, duration)

                            mem_gb = job.memory_mib / 1024.0
                            ssd_gb = (job.ssd_count or 0) * 375.0

                            cpu_cost = job.cpu * job.cpu_price_per_sec
                            mem_cost = mem_gb * job.memory_price_per_sec
                            ssd_cost = ssd_gb * (job.ssd_price_per_gb_sec or 0.0)

                            task.estimated_cost = float(duration * (cpu_cost + mem_cost + ssd_cost))

                            logger.info(f"Task {task.id} estimated cost: ${task.estimated_cost:.6f} ({duration:.1f}s on {job.name})")

                db.add(task)

                should_auto_escalate_resource_failure = task.failure_code in {"OOM", "DISK_SPACE"}

                # 🔹 Auto-Escalation Logic (Silent Retry)
                escalated = False
                if status == TaskStatus.FAILURE.value and should_auto_escalate_resource_failure:
                    from app.core.config import settings
                    task_details = task.details or {}
                    retry_count = task_details.get("retry_count", 0)

                    if retry_count >= MAX_AUTO_ESCALATION_ATTEMPTS:
                        logger.warning(
                            f"Task {task.id} failed with {task.failure_code} but max escalation attempts "
                            f"({MAX_AUTO_ESCALATION_ATTEMPTS}) reached — not escalating."
                        )
                    elif not task.job_id:
                        logger.warning(
                            f"Task {task.id} failed with {task.failure_code} but has no job_id — cannot determine next tier."
                        )
                    else:
                        from app.services.tasks.jobs import get_active_jobs
                        from app.core.execution.tier_orchestrator import TierOrchestrator
                        from app.core.execution.dispatcher import TaskDispatcher

                        available_jobs = await get_active_jobs()
                        current_job = next((j for j in available_jobs if j.id == task.job_id), None)

                        if current_job:
                            next_tier = TierOrchestrator.get_next_tier_for_failure(
                                current_job,
                                available_jobs,
                                task.failure_code,
                            )
                            if next_tier:
                                logger.warning(
                                    "task_resource_escalating",
                                    task_id=str(task.id),
                                    failure_code=task.failure_code,
                                    current_tier=current_job.name,
                                    next_tier=next_tier.name,
                                    mem_max_mib=(task.performance_metrics or {}).get("mem_max_mib"),
                                    allocated_mem_mib=current_job.memory_mib,
                                )

                                task.progress_message = f"Attempt failed ({task.failure_code}). Escalating to {next_tier.name}..."
                                original_args = task_details.get("args", {})
                                toolcall_id = task.toolcall_id

                                await db.commit()
                                await db.refresh(task)

                                try:
                                    new_task = await TaskDispatcher.dispatch(
                                        session_id=str(task.session_id),
                                        name=task.name,
                                        job_name=next_tier.name,
                                        args=original_args,
                                        parent_task_id=task.parent_id,
                                        toolcall_id=toolcall_id,
                                        description=task.description,
                                        tool_display_name=task.name,
                                        is_background=True,
                                        retry_count=retry_count + 1,
                                        escalated_from_id=task.id
                                    )
                                except Exception as dispatch_err:
                                    logger.error(
                                        f"Task {task.id} {task.failure_code} escalation dispatch failed: {dispatch_err}",
                                        exc_info=True,
                                    )
                                    # Dispatch failed — original task is already committed as
                                    # FAILURE. Fall through to publish terminal FAILURE state.
                                else:
                                    if task.name == "preprocess_asset":
                                        asset_id = original_args.get("asset_id")
                                        if asset_id:
                                            await db.execute(
                                                update(Asset)
                                                .where(Asset.id == UUID(asset_id))
                                                .values(created_by_task_id=new_task.id)
                                            )

                                    # Dispatch succeeded — now tell the user escalation is underway.
                                    await publish_task_state(task, user_id=str(session.user_id) if session.user_id else None)
                                    await clear_cached_task_state(task.id)
                                    escalated = True
                            else:
                                logger.error(
                                    f"Task {task.id} failed with {task.failure_code}, but no higher tier available for escalation."
                                )
                if not escalated:
                    await db.commit()
                    await db.refresh(task)
                    await clear_cached_task_state(task.id)

                    # Post-scout orchestration (dispatch preprocess or purge)
                    if task.name == "scout_asset":
                        try:
                            if status == TaskStatus.SUCCESS.value:
                                await self._handle_scout_completion(db, task)
                            elif status in (TaskStatus.FAILURE.value, TaskStatus.CANCELLED.value):
                                await self._handle_scout_failure(db, task)
                        except Exception as scout_exc:
                            logger.warning(
                                f"[finalize_task] scout follow-up failed: {scout_exc}",
                                exc_info=True,
                            )

                    # Publish BEFORE cleanup — cleanup can be slow/fail and must not
                    # block the frontend from receiving the terminal state.
                    logger.info(f"[finalize_task] publishing task state: task_id={task.id} status={task.status}")
                    await publish_task_state(task, user_id=str(session.user_id) if session.user_id else None)

                    # Post-publish cleanup (failure/cancel asset teardown for preprocess tasks)
                    if status in (TaskStatus.FAILURE.value, TaskStatus.CANCELLED.value) and task.name == "preprocess_asset":
                        try:
                            await self._handle_preprocessing_failure(db, task)
                            await db.commit()
                        except Exception as cleanup_exc:
                            logger.warning(
                                f"[finalize_task] preprocessing cleanup failed (task state already published): {cleanup_exc}",
                                exc_info=True,
                            )

                # Reserve task-tree reaping for non-upload workflows. Uploaded asset
                # cleanup is owned by AssetCleanupService to avoid soft+hard double cleanup.
                if (
                    status in [TaskStatus.FAILURE.value, TaskStatus.CANCELLED.value]
                    and not escalated
                    and task.name != "preprocess_asset"
                ):
                    from app.core.celery.celery_app import celery_app
                    celery_app.send_task("reap_task_tree", args=[str(task_id)])

                # Agent graph resume is isolated in its own try/except so a LangGraph/Redis failure
                # cannot propagate to the outer except and trigger the emergency handler, which would
                # overwrite an already-committed SUCCESS result with FAILURE.
                if task.toolcall_id and not task.parent_id and not escalated:
                    try:
                        await self._resume_agent_graph(
                            task=task,
                            session=session,
                            result=result,
                            display_message=display_message,
                            synced_assets=synced_assets,
                        )
                    except Exception as resume_err:
                        logger.error(f"[finalize_task] agent graph resume failed for task {task.id}: {resume_err}", exc_info=True)

                return {"status": "success", "task_id": str(task.id)}

            except Exception as e:
                logger.error(f"Failed to finalize task {task_id}: {e}", exc_info=True)
                await db.rollback()

                # Emergency Status Update: If the main finalization fails (e.g. sync_artifacts error),
                # we must ensure the task is marked as FAILED so it doesn't get stuck in 'RUNNING' forever.
                # We use a fresh session because the primary one was just rolled back.
                try:
                    async with database_service.get_session_maker() as emergency_db:
                        stmt = select(Task).where(Task.id == task_id).options(selectinload(Task.session))
                        res = await emergency_db.execute(stmt)
                        emergency_task = res.scalars().first()

                        if emergency_task:
                            emergency_task.status = TaskStatus.FAILURE.value
                            emergency_task.progress_message = f"Platform Error: {str(e)}"
                            emergency_task.finished_at = datetime.now(timezone.utc)
                            emergency_task.result = {
                                "message": f"An internal error occurred during task finalization: {str(e)}",
                                "error_details": {"phase": "finalize_task", "error_type": e.__class__.__name__}
                            }
                            emergency_db.add(emergency_task)
                            await emergency_db.commit()

                            await clear_cached_task_state(task_id)
                            await publish_task_state(
                                emergency_task,
                                user_id=str(emergency_task.session.user_id) if emergency_task.session and emergency_task.session.user_id else None
                            )
                            logger.info(f"Emergency: Marked task {task_id} as FAILED and published state.")
                except Exception as emergency_err:
                    logger.critical(f"Critical Failure: Could not perform emergency task update for {task_id}: {emergency_err}")

                return {"error": str(e)}

    async def cancel_task_for_deleted_asset(self, task_id: UUID, reason: str = "Asset deleted by user") -> None:
        """Revoke a running task because its asset is being deleted by the user.

        Best-effort: failures are logged but never propagated — asset deletion proceeds regardless.
        """
        from app.constants.task_status import TERMINAL_STATUSES
        from app.core.execution import ExecutorRegistry

        async with database_service.get_session_maker() as db:
            task = await db.get(Task, task_id)
            if not task or task.status in TERMINAL_STATUSES:
                return
            if task.external_id:
                try:
                    executor = ExecutorRegistry.get(task.executor)
                    await executor.revoke(task.external_id)
                except Exception as e:
                    logger.warning(f"[DeleteAsset] Executor cancel failed for task {task_id}: {e}")
            task.status = TaskStatus.CANCELLED.value
            task.result = {"error": reason}
            db.add(task)
            await db.commit()
            await clear_cached_task_state(task.id)
            logger.info(f"[DeleteAsset] Cancelled task {task_id} ({reason})")

    async def cancel_active_preprocess_tasks_for_asset(self, asset_id: UUID, reason: str = "Asset deleted by user") -> None:
        """Fallback cancel for preprocess tasks linked by args.asset_id.

        Covers the race where a preprocess task has been dispatched but the
        asset.created_by_task_id link has not been written yet.
        """
        from app.core.execution import ExecutorRegistry

        async with database_service.get_session_maker() as db:
            stmt = select(Task).where(
                Task.name == "preprocess_asset",
                Task.status.in_(list(ACTIVE_STATUSES)),
                Task.details.contains({"args": {"asset_id": str(asset_id)}}),
            )
            result = await db.execute(stmt)
            tasks = result.scalars().all()

            for task in tasks:
                try:
                    if task.external_id:
                        executor = ExecutorRegistry.get(task.executor)
                        await executor.revoke(task.external_id)
                except Exception as e:
                    logger.warning(f"[DeleteAsset] Fallback cancel failed for asset {asset_id}, task {task.id}: {e}")

                task.status = TaskStatus.CANCELLED.value
                task.result = {"error": reason}
                db.add(task)

            if tasks:
                await db.commit()
                for task in tasks:
                    await clear_cached_task_state(task.id)
                logger.info(f"[DeleteAsset] Cancelled {len(tasks)} active preprocess task(s) for asset {asset_id}")

    async def cancel_active_tasks_for_session(self, session_id: UUID | str, reason: str = "Session deleted") -> int:
        """Cancel all active tasks for a session, retaining task rows for audit."""
        from app.core.execution import ExecutorRegistry

        session_uuid = UUID(str(session_id))
        async with database_service.get_session_maker() as db:
            stmt = select(Task).where(
                Task.session_id == session_uuid,
                Task.status.in_(list(ACTIVE_STATUSES)),
            )
            tasks = (await db.execute(stmt)).scalars().all()

            for task in tasks:
                try:
                    if task.external_id:
                        executor = ExecutorRegistry.get(task.executor)
                        await executor.revoke(task.external_id)
                except Exception as e:
                    logger.warning(f"[SessionCleanup] Executor cancel failed for task {task.id}: {e}")

                task.status = TaskStatus.CANCELLED.value
                task.result = {"error": reason}
                db.add(task)

            if tasks:
                await db.commit()
                for task in tasks:
                    await clear_cached_task_state(task.id)
            return len(tasks)

    async def cleanup_zombie_tasks(self, threshold_minutes: float = 3.0) -> str:
        """Find and finalize zombie tasks, and clean up stale uploads.

        Detection is heartbeat-only: any active task that hasn't updated in
        threshold_minutes is considered dead. No infrastructure API calls are made.
        """
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select, text
        from app.constants.task_status import ACTIVE_STATUSES, TERMINAL_STATUSES
        from app.core.execution.contracts import TaskExecutionResult
        from app.models.task import Task
        from app.models.files import Asset, AssetStatus
        from app.services.assets.cleanup import asset_cleanup_service
        from app.core.logging import logger

        now = datetime.now(timezone.utc)
        logger.info("zombie_cleanup_started")

        lock_id = 842917531

        # Hold the advisory lock for the duration of cleanup using a single
        # long-lived connection so it isn't auto-released when the session exits.
        async with database_service.get_session_maker() as lock_session:
            lock_res = await lock_session.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id}
            )
            if not bool(lock_res.scalar()):
                logger.info("zombie_cleanup_skipped_lock_held")
                return "Zombie cleanup skipped: another reaper is already running"

            try:
                _PAGE_SIZE = 100
                all_zombies: list = []
                probe_after_minutes = 2.0
                from app.core.execution import ExecutorRegistry

                # 1. Build a stable snapshot of active task IDs (ordered) to avoid
                # offset-pagination skips while task statuses mutate during scanning.
                async with database_service.get_session_maker() as session:
                    id_stmt = (
                        select(Task.id)
                        .where(Task.status.in_(list(ACTIVE_STATUSES)))
                        .order_by(Task.created_at, Task.id)
                    )
                    active_task_ids = list((await session.execute(id_stmt)).scalars().all())

                # 1a. Process snapshot IDs in chunks.
                for idx in range(0, len(active_task_ids), _PAGE_SIZE):
                    chunk_ids = active_task_ids[idx: idx + _PAGE_SIZE]
                    if not chunk_ids:
                        continue

                    async with database_service.get_session_maker() as session:
                        stmt = (
                            select(Task)
                            .where(Task.id.in_(chunk_ids))
                            .order_by(Task.created_at)
                        )
                        res = await session.execute(stmt)
                        page = res.scalars().all()

                        # 1a. Heartbeat-based zombie detection: silence > threshold = dead.
                        zombies = self._find_zombies(page, threshold_minutes=threshold_minutes)
                        for z in zombies:
                            logger.warning(f"Zombie detected (no heartbeat): task {z['task_id']}")
                        all_zombies.extend(zombies)

                        # 1b. GCP terminal-state probe: if the backend already says the
                        # execution is finished, we can finalize before the full heartbeat
                        # cutoff. This is only applied after a short silence window so we
                        # don't spam the cloud control plane on healthy tasks.
                        for t in page:
                            if t.status not in ACTIVE_STATUSES or not t.updated_at:
                                continue
                            if t.external_id in (None, "", "unknown"):
                                continue
                            if t.executor not in {"cloud_run", "batch"}:
                                continue

                            updated_at = t.updated_at.replace(tzinfo=timezone.utc) if t.updated_at.tzinfo is None else t.updated_at
                            if now - updated_at < timedelta(minutes=probe_after_minutes):
                                continue

                            try:
                                executor = ExecutorRegistry.get(t.executor)
                                runtime_status = await executor.get_runtime_status(t.external_id)
                            except Exception as e:
                                logger.debug(f"[ZombieCleanup] GCP terminal probe failed for task {t.id}: {e}")
                                runtime_status = None

                            if runtime_status:
                                logger.warning(f"Zombie detected (GCP terminal): task {t.id}")
                                message = {
                                    TaskStatus.SUCCESS.value: "Task backend already reported a successful completion.",
                                    TaskStatus.CANCELLED.value: "Task backend already reported a cancelled state.",
                                }.get(runtime_status, "Task backend already reported a terminal state.")
                                all_zombies.append({
                                    "task_id": t.id,
                                    "skip_revoke": True,
                                    "result": TaskExecutionResult(
                                        task_id=t.id,
                                        external_id=t.external_id,
                                        session_id=t.session_id,
                                        status=runtime_status,
                                        name=t.name,
                                        message=message,
                                        payload={"reason": "GCP execution already terminal", "runtime_status": runtime_status},
                                    ),
                                })

                        # 1c. Orphan detection: active child whose parent is terminal.
                        parent_ids = [t.parent_id for t in page if t.parent_id is not None]
                        if parent_ids:
                            p_stmt = select(Task.id, Task.status).where(Task.id.in_(parent_ids))
                            parent_rows = (await session.execute(p_stmt)).all()
                            parent_statuses = {row[0]: row[1] for row in parent_rows}

                            for t in page:
                                if t.parent_id is not None:
                                    p_status = parent_statuses.get(t.parent_id)
                                    if p_status in TERMINAL_STATUSES:
                                        logger.warning(f"Orphan detected: Task {t.id} has parent {t.parent_id} in state {p_status}")
                                        all_zombies.append({
                                            "task_id": t.id,
                                            "result": TaskExecutionResult(
                                                task_id=t.id,
                                                external_id=t.external_id,
                                                session_id=t.session_id,
                                                status=TaskStatus.CANCELLED.value,
                                                name=t.name,
                                                message=f"Parent workflow is {p_status}",
                                                payload={"reason": "Parent process terminated"},
                                            ),
                                        })

                # 2. Cleanup Stale Uploads (Assets stuck in UPLOADING for > 2h)
                stale_upload_threshold = now - timedelta(hours=2)
                async with database_service.get_session_maker() as session:
                    stale_stmt = (
                        select(Asset).where(
                            Asset.status == AssetStatus.UPLOADING.value,
                            Asset.deleted_at.is_(None),
                            Asset.updated_at < stale_upload_threshold,
                        )
                    )
                    stale_assets = (await session.execute(stale_stmt)).scalars().all()

                for stale_asset in stale_assets:
                    logger.warning(f"[ZombieCleanup] Stale upload detected (>2h): asset_id={stale_asset.id}")
                    try:
                        await asset_cleanup_service.cleanup_asset(
                            stale_asset.id,
                            reason="Stale upload detected",
                            include_related_assets=True,
                        )
                    except Exception as e:
                        logger.warning(f"[ZombieCleanup] Stale upload purge failed for {stale_asset.id}: {e}")

                # 3. Cleanup stalled ingest ghost-task states.
                stalled_ingest_cutoff = now - timedelta(minutes=30)
                async with database_service.get_session_maker() as session:
                    stalled_ingest_stmt = (
                        select(Asset).where(
                            Asset.status.in_([AssetStatus.PENDING_INGEST.value, AssetStatus.SCOUTING.value]),
                            Asset.deleted_at.is_(None),
                            Asset.updated_at < stalled_ingest_cutoff,
                        )
                    )
                    stalled_ingest_assets = (await session.execute(stalled_ingest_stmt)).scalars().all()

                for stalled_asset in stalled_ingest_assets:
                    logger.warning(
                        f"[ZombieCleanup] Stalled ingest asset detected: asset_id={stalled_asset.id} status={stalled_asset.status}"
                    )
                    try:
                        await asset_cleanup_service.handle_ingest_failure(
                            stalled_asset.id,
                            reason=f"Asset stuck in {stalled_asset.status}",
                            mark_failed=True,
                        )
                    except Exception as e:
                        logger.warning(f"[ZombieCleanup] Stalled ingest cleanup failed for {stalled_asset.id}: {e}")

                # 4. Cleanup Orphan PROCESSING Assets
                orphan_asset_cutoff = now - timedelta(minutes=threshold_minutes * 2)
                async with database_service.get_session_maker() as session:
                    from sqlalchemy import or_
                    from app.models.task import Task as TaskModel
                    orphan_stmt = (
                        select(Asset)
                        .outerjoin(TaskModel, TaskModel.id == Asset.created_by_task_id)
                        .where(
                            Asset.status == AssetStatus.PROCESSING.value,
                            Asset.deleted_at.is_(None),
                            Asset.updated_at < orphan_asset_cutoff,
                            or_(
                                Asset.created_by_task_id.is_(None),
                                sa.and_(
                                    Asset.created_by_task_id.is_not(None),
                                    TaskModel.id.is_(None),
                                ),
                                TaskModel.status.in_(list(TERMINAL_STATUSES)),
                            ),
                        )
                    )
                    orphan_assets = (await session.execute(orphan_stmt)).scalars().all()

                for oa in orphan_assets:
                    logger.warning(f"[ZombieCleanup] Orphan PROCESSING asset {oa.id} (task missing or terminal) — purging")
                    try:
                        await asset_cleanup_service.cleanup_asset(oa.id, reason="Orphan processing asset detected", include_related_assets=True)
                    except Exception as e:
                        logger.warning(f"[ZombieCleanup] Orphan asset purge failed for {oa.id}: {e}")

                # 5. Process Zombie Finalization
                if all_zombies:
                    deduped_zombies: dict[UUID, dict] = {}
                    for z in all_zombies:
                        existing = deduped_zombies.get(z["task_id"])
                        if existing:
                            existing["skip_revoke"] = existing.get("skip_revoke", False) or z.get("skip_revoke", False)
                            existing["result"] = z["result"]
                            continue
                        deduped_zombies[z["task_id"]] = z

                    zombie_task_ids = list(deduped_zombies.keys())
                    logger.info(f"Processing finalization for {len(zombie_task_ids)} zombie tasks...")

                    async with database_service.get_session_maker() as session:
                        cancel_stmt = select(Task).where(
                            Task.id.in_(zombie_task_ids),
                            Task.status.in_(list(ACTIVE_STATUSES)),
                            Task.external_id.is_not(None),
                        )
                        cancel_tasks = (await session.execute(cancel_stmt)).scalars().all()

                    cancel_tasks_by_id = {}
                    for task in cancel_tasks:
                        cancel_tasks_by_id[task.id] = task
                        try:
                            zombie_meta = deduped_zombies.get(task.id, {})
                            if not zombie_meta.get("skip_revoke"):
                                executor = ExecutorRegistry.get(task.executor)
                                await executor.revoke(task.external_id)
                        except Exception as e:
                            logger.warning(f"[ZombieCleanup] Failed to cancel task {task.id}: {e}")

                    # Enrich zombie failure codes from executor backends before finalizing.
                    # This recovers resource-failure signals for container-level kills or
                    # backend-detected terminal failures where the runner never calls
                    # state.finalize(). Without this, those tasks get finalized without
                    # a stable failure_code and auto-escalation never triggers.
                    for z in deduped_zombies.values():
                        task = cancel_tasks_by_id.get(z["task_id"])
                        if (
                            task
                            and task.external_id
                            and z["result"].status == TaskStatus.FAILURE.value
                            and not z["result"].failure_code
                        ):
                            try:
                                executor = ExecutorRegistry.get(task.executor)
                                inferred_code = await executor.get_failure_code(task.external_id)
                                if inferred_code:
                                    z["result"].failure_code = inferred_code
                                    logger.warning(
                                        f"[ZombieCleanup] Executor-inferred failure_code={inferred_code} "
                                        f"for zombie task {task.id} — auto-escalation will trigger."
                                    )
                            except Exception as e:
                                logger.debug(
                                    f"[ZombieCleanup] Could not infer failure code for task {task.id}: {e}"
                                )

                    for z in deduped_zombies.values():
                        await self.finalize_task(
                            task_id=z["task_id"],
                            status=z["result"].status,
                            result=z["result"],
                            display_message=z["result"].message,
                        )

                return "Zombie cleanup completed"
            finally:
                try:
                    await lock_session.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id}
                    )
                except Exception as e:
                    logger.warning(f"zombie_cleanup_unlock_failed: {e}")

    @staticmethod
    def _find_zombies(tasks: list, threshold_minutes: float = 2.0) -> list:
        """Identify tasks that have stopped reporting progress/heartbeats."""
        from datetime import datetime, timezone, timedelta
        from app.constants.task_status import TaskStatus, ACTIVE_STATUSES
        from app.core.execution.contracts import TaskExecutionResult

        zombie_threshold = timedelta(minutes=threshold_minutes)
        now = datetime.now(timezone.utc)
        zombies = []

        for t in tasks:
            if t.status not in ACTIVE_STATUSES or not t.updated_at:
                continue

            updated_at = t.updated_at.replace(tzinfo=timezone.utc) if t.updated_at.tzinfo is None else t.updated_at
            if now - updated_at > zombie_threshold:
                failure_result = TaskExecutionResult(
                    task_id=t.id,
                    external_id=t.external_id,
                    session_id=t.session_id,
                    status=TaskStatus.FAILURE.value,
                    name=t.name,
                    message="Task stopped reporting progress within the allowed window. This may indicate startup delay, a worker crash, or loss of connectivity before progress began.",
                    payload={"reason": f"No heartbeat received for {threshold_minutes} minutes"},
                )
                zombies.append({"task_id": t.id, "result": failure_result})

        return zombies

    async def _handle_preprocessing_failure(self, db: AsyncSession, task: Task):
        """Cleanup logic when an asset optimization job fails."""
        asset_id = task.details.get("args", {}).get("asset_id")
        def _task_failure_message(default: str = "Preprocess task failed.") -> str:
            result = getattr(task, "result", None) or {}
            error_details = result.get("error_details") if isinstance(result, dict) else {}
            return (
                (error_details or {}).get("user_message")
                or (result.get("message") if isinstance(result, dict) else None)
                or (result.get("error") if isinstance(result, dict) else None)
                or getattr(task, "progress_message", None)
                or getattr(task, "message", None)
                or default
            )

        if asset_id:
            from app.services.assets.service import asset_service
            try:
                asset = await db.get(Asset, UUID(asset_id))
                if asset and asset.status != AssetStatus.CANCELLED:
                    if bool((task.details or {}).get("args", {}).get("runtime_rebuild")):
                        # Runtime rebuilds are repair jobs for already-ingested assets.
                        # If the repair fails, keep the existing asset/data visible and
                        # store the reason instead of routing through ingest cleanup.
                        from app.utils.task_messages import publish_asset_state

                        clean_metadata = dict(asset.metadata_ or {})
                        clean_metadata["tile_runtime_rebuild_error"] = {
                            "task_id": str(task.id),
                            "failure_code": task.failure_code,
                            "message": _task_failure_message("Runtime rebuild failed."),
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                        asset.metadata_ = clean_metadata
                        if asset.status != AssetStatus.READY:
                            asset.status = AssetStatus.READY
                        asset.updated_at = datetime.now(timezone.utc)
                        db.add(asset)
                        await db.commit()
                        await publish_asset_state(asset)
                        logger.warning(
                            "DuckDB tile runtime rebuild failed without purging asset",
                            extra={"asset_id": asset_id, "task_id": str(task.id), "failure_code": task.failure_code},
                        )
                        return

                    had_crs_override = bool((asset.metadata_ or {}).get("crs_override"))
                    if task.failure_code == "DATA_VALIDATION" and had_crs_override:
                        # User assigned a CRS that failed validation (e.g. wrong projection,
                        # swapped lat/lon). Original file is untouched — let them retry with
                        # a different CRS without re-uploading. Clear the bad override.
                        from app.constants.assets import make_blocking_issue, ASSET_BLOCKING_ISSUE_MISSING_CRS
                        error_msg = (
                            ((task.result or {}).get("error_details") or {}).get("user_message")
                            or _task_failure_message("CRS validation failed. Please assign a different CRS.")
                            or "CRS validation failed. Please assign a different CRS."
                        )
                        # Directly clear crs_override on the asset object before calling
                        # update_status. SQLAlchemy's identity map ensures update_status
                        # sees the same object, so no merge can resurrect the old override.
                        clean_metadata = dict(asset.metadata_ or {})
                        clean_metadata.pop("crs_override", None)
                        asset.metadata_ = clean_metadata
                        await asset_service.update_status(
                            UUID(asset_id),
                            AssetStatus.ACTION_REQUIRED,
                            db,
                            blocking_issues=[make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, error_msg)],
                        )
                        return

                    # The source upload already exists by the time preprocess_asset runs.
                    # A tiling/optimization failure must not purge that source object:
                    # keep the asset visible as FAILED so the user can retry processing
                    # without paying the upload cost again.
                    failure_metadata = dict(asset.metadata_ or {})
                    failure_metadata["preprocess_error"] = {
                        "task_id": str(task.id),
                        "failure_code": task.failure_code,
                        "message": _task_failure_message(),
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                    await asset_service.update_status(
                        UUID(asset_id),
                        AssetStatus.FAILED,
                        db,
                        metadata=failure_metadata,
                    )
                    logger.warning(
                        "Preprocess task failed without purging uploaded source asset",
                        extra={"asset_id": asset_id, "task_id": str(task.id), "failure_code": task.failure_code},
                    )
                    return
            except Exception:
                # Don't let cleanup errors block task finalization and SSE publish.
                logger.warning(
                    "Preprocessing failure cleanup failed; continuing to publish task state",
                    extra={"asset_id": asset_id, "task_id": str(task.id)},
                    exc_info=True,
                )

    async def _handle_scout_completion(self, db: AsyncSession, task: Task) -> None:
        """Post-scout orchestration: delete failed assets or dispatch preprocess."""
        asset_id = task.details.get("args", {}).get("asset_id")
        if not asset_id:
            return

        from app.services.assets.service import asset_service
        await asset_service.dispatch_preprocess_if_needed(db, asset_id)

    async def _handle_scout_failure(self, db: AsyncSession, task: Task) -> None:
        """Ensure scout failures don't leave assets stuck in PROCESSING."""
        asset_id = task.details.get("args", {}).get("asset_id")
        if not asset_id:
            return
        try:
            await db.commit()
            from app.services.assets.cleanup import asset_cleanup_service

            await asset_cleanup_service.handle_ingest_failure(
                asset_id,
                reason="Scout task failed",
                mark_failed=True,
            )
        except Exception:
            logger.warning(
                "scout_failure_status_update_failed",
                extra={"asset_id": asset_id, "task_id": str(task.id)},
                exc_info=True,
            )

    async def _resume_agent_graph(
        self,
        task: Task,
        session: Session,
        result: TaskExecutionResult,
        display_message: Optional[str],
        synced_assets: list[tuple[Asset, bool]] | None = None,
    ):
        """Resumes the LangGraph execution context for a finished tool call."""
        from app.services.agent_service import get_agent, get_session_files_from_db
        from app.schemas.agent import AgentContext
        from langchain_core.messages import HumanMessage as LCHumanMessage

        # Staleness guard: if the user sent a new message after this task was created,
        # the conversation has moved on — skip resume to avoid a stale/wrong response.
        agent = get_agent()
        graph_state = await agent._get_graph_state(str(session.id))
        if graph_state and graph_state.values:
            graph_messages = graph_state.values.get("messages", [])
            task_created_at = task.created_at.replace(tzinfo=timezone.utc) if task.created_at.tzinfo is None else task.created_at
            for gm in graph_messages:
                if not isinstance(gm, LCHumanMessage):
                    continue
                if (getattr(gm, "additional_kwargs", {}) or {}).get("is_task_update"):
                    continue
                msg_ts_str = (getattr(gm, "additional_kwargs", {}) or {}).get("created_at")
                if not msg_ts_str:
                    continue
                try:
                    from datetime import datetime as _dt
                    msg_ts = _dt.fromisoformat(msg_ts_str)
                    if msg_ts.tzinfo is None:
                        msg_ts = msg_ts.replace(tzinfo=timezone.utc)
                    if msg_ts > task_created_at:
                        logger.warning(
                            "resume_skipped_stale_task",
                            task_id=str(task.id),
                            task_name=task.name,
                            session_id=str(session.id),
                        )
                        return
                except Exception:
                    pass

        if task.status == TaskStatus.SUCCESS.value:
            registered_lines = []
            if synced_assets:
                from app.services.assets.aliases import list_session_asset_alias_rows

                alias_rows = await list_session_asset_alias_rows(str(session.id))
                alias_by_uuid = {row["asset_id"]: row["alias"] for row in alias_rows}
                for asset, is_new in synced_assets:
                    short_code = alias_by_uuid.get(str(asset.id))
                    if not short_code:
                        continue
                    status_label = "new" if is_new else "updated"
                    registered_lines.append(f'- "{asset.name}" ({status_label}) -> asset_id: {short_code}')
            content = build_terminal_task_notice(
                status=task.status,
                task_name=task.name,
                display_message=display_message,
                result_message=result.message,
                payload=result.payload,
                registered_assets=registered_lines or None,
            )
        elif task.status == TaskStatus.CANCELLED.value:
            content = build_terminal_task_notice(
                status=task.status,
                display_message=display_message,
                result_message=result.message,
                payload=result.payload,
            )
        else:
            from app.core.agents.tools.internal import get_internal_tool_by_name

            if task.failure_code == "OOM":
                _retry_count = (task.details or {}).get("retry_count", 0)
                if _retry_count >= MAX_AUTO_ESCALATION_ATTEMPTS:
                    _oom_prefix = (
                        f"This operation ran out of memory and automatic escalation has been exhausted "
                        f"after {_retry_count} attempt(s). "
                    )
                else:
                    _oom_prefix = "This operation ran out of memory at the highest available compute tier. "
                failure_hint = (
                    _oom_prefix
                    + "Do not retry with the same approach. Instead, try one of: "
                    "(1) a DuckDB or PyArrow approach (both read GeoParquet without loading full geometry into memory), "
                    "(2) apply a bounding-box filter to reduce dataset size before the operation, "
                    "(3) split the operation into smaller geographic chunks and union the results."
                )
            elif task.failure_code == "TIMEOUT":
                tool_entry = get_internal_tool_by_name(task.name)
                tool_hint = (
                    tool_entry["spec"].failure_hint
                    if tool_entry and tool_entry.get("spec") and tool_entry["spec"].failure_hint
                    else None
                )
                failure_hint = tool_hint or (
                    "This operation exceeded the maximum allowed execution time. "
                    "Do not retry with the same approach. Instead, try one of: "
                    "For vector/tabular data: (1) use query_dataset or DuckDB instead of loading into memory, "
                    "(2) apply a bounding-box filter or SAMPLE clause to reduce dataset size, "
                    "(3) split into smaller geographic chunks. "
                    "For raster data: (1) use rasterio windowed reading instead of loading the full array, "
                    "(2) clip to a smaller AOI before processing, "
                    "(3) reduce resolution using overview levels."
                )
            else:
                tool_entry = get_internal_tool_by_name(task.name)
                failure_hint = (
                    tool_entry["spec"].failure_hint
                    if tool_entry and tool_entry.get("spec") and tool_entry["spec"].failure_hint
                    else None
                )
            content = build_terminal_task_notice(
                status=task.status,
                result_message=result.message,
                payload=result.payload,
                failure_hint=failure_hint,
            )

        task_message = HumanMessage(
            content=content,
            additional_kwargs={
                "created_at": datetime.now(timezone.utc).isoformat(),
                "is_task_update": True,
                "task_id": task.id,
            },
        )

        await publish_event(EventEnvelope(
            event_type=EventType.AGENT_TASK_COMPLETED,
            data={"task_id": task.id},
            session_id=str(session.id),
            user_id=str(session.user_id) if session.user_id else None,
        ))

        files = await get_session_files_from_db(str(session.id))
        agent_context = AgentContext(
            files=files,
            session_id=session.id,
            user_id=session.user_id,
            is_manual_invocation=True,
        )

        if task.trace_id:
            from app.core.context import set_trace_id
            set_trace_id(task.trace_id)
        session_id_str = str(session.id)
        user_id_str = str(session.user_id) if session.user_id else None
        try:
            await publish_event(EventEnvelope(
                event_type=EventType.AGENT_RESUME_STARTED,
                data={"task_id": task.id},
                session_id=session_id_str,
                user_id=user_id_str,
            ))
            try:
                async for event in agent.get_stream_response(task_message, agent_context):
                    await publish_event(event)
            except Exception as stream_err:
                logger.error(
                    "resume_stream_failed",
                    session_id=session_id_str,
                    task_id=str(task.id),
                    error=str(stream_err),
                    exc_info=True,
                )
                ts = datetime.now(timezone.utc).isoformat()
                await publish_event(EventEnvelope(
                    event_type=EventType.CHAT_MODEL_STREAM,
                    data={
                        "chunk": {"content": "I encountered an issue processing the task result. Please try sending your message again."},
                        "created_at": ts,
                    },
                    session_id=session_id_str,
                    user_id=user_id_str,
                ))
        finally:
            await publish_event(EventEnvelope(
                event_type=EventType.END,
                session_id=session_id_str,
                user_id=user_id_str,
            ))

# Singleton
task_service = TaskService()
