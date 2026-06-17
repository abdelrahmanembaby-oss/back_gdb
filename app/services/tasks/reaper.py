"""Unified Task Reaper Service.

Centralizes all task rollback, asset purging, and failure-tree cleanup logic.
Uses recursive CTEs for high-performance tree traversal.
"""

from typing import List, Optional
from uuid import UUID
from datetime import datetime, timezone
import sqlalchemy as sa
from sqlalchemy import select, delete
from app.services.database import database_service
from app.models.task import Task
from app.models.files import Asset, AssetFile, Upload, AssetStatus, AssetFileStatus
from app.core.logging import logger

class TaskReaper:
    """Industrial reaper for cleaning up failed task trees."""

    async def reap(self, task_id: UUID) -> dict:
        """Entry point: Identifies and nukes every artifact linked to this failure.

        This includes:
        1. All child tasks (recursive).
        2. All escalated attempts (recursive).
        3. All AssetFiles created by any task in the tree.
        4. All Assets created by any task in the tree.
        5. Physical files in GCS.
        6. Orphaned assets (assets left with 0 files).
        """
        logger.info(f"REAPER: Starting cleanup for task tree {task_id}")

        try:
            # 1. Find all Task IDs in the "Blast Radius" using recursive CTE
            all_related_task_ids = await self._get_failure_tree_ids(task_id)
            if not all_related_task_ids:
                return {"status": "ignored", "reason": "task_not_found"}

            # 2. 🚀 STOP THE MACHINES: Revoke active tasks via executors
            await self._revoke_running_tasks(all_related_task_ids)

            # 3. Identify all affected assets
            # A: Assets created by these tasks
            # B: Assets whose files were produced by these tasks
            # C: Root assets targeted by preprocess tasks in this failure tree
            async with database_service.get_session_maker() as db:
                affected_asset_ids = set()

                # A
                asset_stmt = select(Asset.id).where(Asset.created_by_task_id.in_(all_related_task_ids))
                asset_res = await db.execute(asset_stmt)
                affected_asset_ids.update(row[0] for row in asset_res.all())

                # B
                file_stmt = select(AssetFile.asset_id).where(AssetFile.created_by_task_id.in_(all_related_task_ids))
                file_res = await db.execute(file_stmt)
                affected_asset_ids.update(row[0] for row in file_res.all())

                # C
                preprocess_root_asset_ids = await self._get_preprocess_root_asset_ids(all_related_task_ids)
                affected_asset_ids.update(preprocess_root_asset_ids)

            # 4. Identify and Purge Physical Files from GCS
            purged_files_count = 0
            if affected_asset_ids:
                purged_files_count = await self.purge_physical_files_for_assets(list(affected_asset_ids), all_related_task_ids)

            # 5. Purge Database Records (Uploads, Assets, AssetFiles)
            stats = await self.purge_db_records_for_assets(
                list(affected_asset_ids), 
                task_ids=all_related_task_ids, 
                hard_delete_assets=True
            )
            
            # Inject counts for logging
            stats["preprocess_roots"] = len(preprocess_root_asset_ids)

            logger.info(
                f"REAPER: Tree {task_id} purged. "
                f"Tasks: {len(all_related_task_ids)}, "
                f"Files: {purged_files_count}, "
                f"Orphans: {stats.get('orphans', 0)}"
            )
            return {"status": "ok", "stats": stats}

        except Exception as e:
            logger.error(f"REAPER: Failed to cleanup tree {task_id}: {e}", exc_info=True)
            raise

    async def purge_physical_files_for_assets(self, asset_ids: List[UUID], task_ids: Optional[List[UUID]] = None) -> int:
        """Single source of truth for physical file deletion (GCS).

        Args:
            asset_ids: Assets whose files (Uploads + AssetFiles) should be purged.
            task_ids: Optional list of task IDs to also catch AssetFiles specifically 
                     created by these tasks (even if asset_id is different).
        """
        from app.services.storage.factory import get_storage_provider
        from app.core.config import settings

        storage_provider = get_storage_provider()
        bucket = settings.storage.gcs_bucket
        paths: set[str] = set()

        async with database_service.get_session_maker() as db:
            # 1. Fetch paths from AssetFiles linked to these assets
            if asset_ids:
                af_stmt = select(AssetFile.storage_path).where(AssetFile.asset_id.in_(asset_ids))
                af_res = await db.execute(af_stmt)
                paths.update(row[0] for row in af_res.all() if row[0])

                # 2. Fetch paths from Uploads linked to these assets
                u_stmt = select(Upload.object_name).where(Upload.asset_id.in_(asset_ids))
                u_res = await db.execute(u_stmt)
                paths.update(row[0] for row in u_res.all() if row[0])

            # 3. If task_ids provided, catch files created by these tasks (e.g. transient outputs)
            if task_ids:
                task_af_stmt = select(AssetFile.storage_path).where(AssetFile.created_by_task_id.in_(task_ids))
                task_af_res = await db.execute(task_af_stmt)
                paths.update(row[0] for row in task_af_res.all() if row[0])

        if not paths:
            return 0

        count = 0
        for path in paths:
            try:
                await storage_provider.delete_file(bucket, path)
                count += 1
            except FileNotFoundError:
                logger.debug(f"REAPER: File already gone: {path}")
                count += 1
            except Exception as e:
                logger.warning(f"REAPER: GCS delete failed for {path}: {e}")

        return count

    async def purge_db_records_for_assets(
        self, 
        asset_ids: List[UUID], 
        task_ids: Optional[List[UUID]] = None, 
        hard_delete_assets: bool = False
    ) -> dict:
        """Clean up DB records for assets and tasks.

        Args:
            asset_ids: Assets to clean.
            task_ids: Tasks to clean (soft-delete AssetFiles created by them).
            hard_delete_assets: If True, Assets and AssetFiles are NUKED. If False, soft-deleted.
                               Uploads are ALWAYS nuked (transient).
        """
        now = datetime.now(timezone.utc)
        orphans_deleted = 0

        async with database_service.get_session_maker() as db:
            # 1. Hard-delete transient Uploads
            if asset_ids:
                await db.execute(delete(Upload).where(Upload.asset_id.in_(asset_ids)))

            # 2. Handle AssetFiles
            if asset_ids:
                if hard_delete_assets:
                    await db.execute(delete(AssetFile).where(AssetFile.asset_id.in_(asset_ids)))
                else:
                    upd_stmt = (
                        sa.update(AssetFile)
                        .where(AssetFile.asset_id.in_(asset_ids))
                        .values(deleted_at=now, status=AssetFileStatus.PURGED)
                    )
                    await db.execute(upd_stmt)

            # 3. Handle specific task-produced AssetFiles (if tasks provided)
            if task_ids:
                if hard_delete_assets:
                    await db.execute(delete(AssetFile).where(AssetFile.created_by_task_id.in_(task_ids)))
                else:
                    upd_stmt = (
                        sa.update(AssetFile)
                        .where(AssetFile.created_by_task_id.in_(task_ids))
                        .values(deleted_at=now, status=AssetFileStatus.PURGED)
                    )
                    await db.execute(upd_stmt)

            # 4. Handle Assets
            if asset_ids:
                if hard_delete_assets:
                    await db.execute(delete(Asset).where(Asset.id.in_(asset_ids)))
                else:
                    upd_stmt = (
                        sa.update(Asset)
                        .where(Asset.id.in_(asset_ids))
                        .values(deleted_at=now, status=AssetStatus.CANCELLED)
                    )
                    await db.execute(upd_stmt)

            # 5. Detect and Purge Orphans (if not already hard deleting everything)
            if not hard_delete_assets and asset_ids:
                from sqlalchemy import exists
                orphan_stmt = (
                    delete(Asset)
                    .where(Asset.id.in_(asset_ids))
                    .where(
                        ~exists().where(AssetFile.asset_id == Asset.id)
                    )
                    .returning(Asset.id)
                )
                orphan_res = await db.execute(orphan_stmt)
                orphans_deleted = len(orphan_res.all())

            await db.commit()
            return {"orphans": orphans_deleted}

    async def _get_failure_tree_ids(self, root_id: UUID) -> List[UUID]:
        """Fetch every task ID in the tree using a native SQLAlchemy recursive CTE."""
        # 1. Seed: Start with the root task
        task_tree = (
            select(Task.id)
            .where(Task.id == root_id)
            .cte(name="task_tree", recursive=True)
        )

        # 2. Recursion: Join children and escalated attempts
        task_tree = task_tree.union_all(
            select(Task.id)
            .join(
                task_tree, 
                (Task.parent_id == task_tree.c.id) | (Task.escalated_from_id == task_tree.c.id)
            )
        )

        # 3. Execution
        async with database_service.get_session_maker() as db:
            stmt = select(task_tree.c.id)
            result = await db.execute(stmt)
            return [row[0] for row in result.all()]

    async def _get_preprocess_root_asset_ids(self, task_ids: List[UUID]) -> List[UUID]:
        """Return root uploaded assets targeted by preprocess tasks in this failure tree."""
        async with database_service.get_session_maker() as db:
            stmt = select(Task.details).where(
                Task.id.in_(task_ids),
                Task.name == "preprocess_asset",
            )
            res = await db.execute(stmt)
            asset_ids: list[UUID] = []
            for (details,) in res.all():
                args = (details or {}).get("args", {})
                asset_id = args.get("asset_id")
                if not asset_id:
                    continue
                try:
                    asset_ids.append(UUID(asset_id))
                except Exception:
                    continue
            return asset_ids

    async def _revoke_running_tasks(self, task_ids: List[UUID]):
        """Actively stop any tasks in the list that are currently running on infrastructure."""
        from app.core.execution import ExecutorRegistry
        from app.constants.task_status import ACTIVE_STATUSES

        async with database_service.get_session_maker() as db:
            # Get only tasks that are in an active state and have an external_id
            stmt = select(Task).where(
                Task.id.in_(task_ids),
                Task.status.in_(ACTIVE_STATUSES),
                Task.external_id.is_not(None)
            )
            res = await db.execute(stmt)
            active_tasks = res.scalars().all()

            for t in active_tasks:
                try:
                    logger.info(f"REAPER: Revoking active {t.executor} task {t.id} (external_id={t.external_id})")
                    executor = ExecutorRegistry.get(t.executor)
                    await executor.revoke(t.external_id)
                except Exception as e:
                    logger.warning(f"REAPER: Failed to revoke task {t.id}: {e}")

# Singleton instance
task_reaper = TaskReaper()
