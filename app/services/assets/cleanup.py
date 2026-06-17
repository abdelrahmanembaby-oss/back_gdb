"""Centralized asset/session cleanup policy for uploaded asset lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.models.files import Asset, AssetFile, AssetFileStatus, AssetStatus, Upload
from app.services.database import database_service


@dataclass
class CleanupSummary:
    asset_ids: list[UUID]
    storage_paths: list[dict]


class AssetCleanupService:
    """Single owner for soft-delete cleanup of uploaded assets and sessions.

    MVP policy:
    - Upload rows are transient and always hard-deleted.
    - User-uploaded assets/files are soft-deleted for auditability.
    - Physical storage is deleted asynchronously after DB cleanup commits.
    - Task rows are retained; running tasks are revoked and marked cancelled.
    """

    async def cleanup_asset(
        self,
        asset_id: UUID | str,
        *,
        reason: str,
        include_related_assets: bool = True,
    ) -> dict:
        asset_uuid = UUID(str(asset_id))
        asset_ids = await self._resolve_asset_scope(asset_uuid, include_related_assets=include_related_assets)
        if not asset_ids:
            return {"status": "ignored", "reason": "asset_not_found"}

        await self._revoke_asset_processing(asset_ids, reason=reason)
        summary = await self._soft_delete_assets(asset_ids)
        self._enqueue_storage_cleanup(asset_uuid, summary)
        return {
            "status": "ok",
            "assets": len(summary.asset_ids),
            "storage_paths": len(summary.storage_paths),
        }

    async def cleanup_session_assets(
        self,
        session_id: UUID | str,
        *,
        reason: str,
        enqueue_storage_cleanup: bool = True,
    ) -> dict:
        session_uuid = UUID(str(session_id))
        async with database_service.get_session_maker() as db:
            stmt = select(Asset.id).where(Asset.session_id == session_uuid)
            asset_ids = [row[0] for row in (await db.execute(stmt)).all()]

        if not asset_ids:
            return {"status": "ok", "assets": 0, "storage_paths": 0}

        await self._revoke_asset_processing(asset_ids, reason=reason)
        summary = await self._soft_delete_assets(asset_ids)
        if enqueue_storage_cleanup:
            self._enqueue_storage_cleanup(session_uuid, summary)
        return {
            "status": "ok",
            "assets": len(summary.asset_ids),
            "storage_paths": len(summary.storage_paths),
        }

    async def handle_ingest_failure(
        self,
        asset_id: UUID | str,
        *,
        reason: str,
        mark_failed: bool = True,
    ) -> dict:
        asset_uuid = UUID(str(asset_id))
        if mark_failed:
            async with database_service.get_session_maker() as db:
                asset = await db.get(Asset, asset_uuid)
                if asset and asset.deleted_at is None and asset.status != AssetStatus.CANCELLED:
                    from app.services.assets.service import asset_service

                    await asset_service.update_status(
                        asset_uuid,
                        AssetStatus.FAILED,
                        db,
                        metadata={
                            "failure_reason": reason,
                            "ingest_error": reason,
                            "ingest_failure_stage": "scout",
                        },
                    )
                    await db.commit()

        return await self.cleanup_asset(asset_uuid, reason=reason, include_related_assets=True)

    async def reconcile_deleted_asset_residue(self, *, grace_minutes: int = 10) -> dict:
        """Fallback sweep for eventually consistent cleanup."""
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=grace_minutes)

        # 1. Reconcile assets already marked as deleted.
        # Walk the deleted asset rows directly so soft-deleted AssetFiles remain
        # visible for storage cleanup retries.
        async with database_service.get_session_maker() as db:
            stmt = (
                select(Asset)
                .where(
                    Asset.deleted_at.is_not(None),
                    Asset.updated_at < cutoff,
                )
                .options(selectinload(Asset.files), selectinload(Asset.uploads))
            )
            deleted_assets = (await db.execute(stmt)).scalars().all()

        summary = self._build_cleanup_summary(deleted_assets)
        asset_ids = summary.asset_ids

        cleaned = 0
        for asset_id in asset_ids:
            try:
                await self.cleanup_asset(asset_id, reason="Deleted asset reconciliation", include_related_assets=False)
                cleaned += 1
            except Exception as e:
                logger.warning(f"[CleanupReconciler] Asset reconciliation failed for {asset_id}: {e}")

        # 2. Reconcile assets belonging to deleted sessions
        orphans_cleaned = await self.reconcile_orphaned_session_assets()

        return {
            "status": "ok", 
            "assets_reconciled": cleaned,
            "orphans_reconciled": orphans_cleaned
        }

    async def reconcile_orphaned_session_assets(self) -> int:
        """Find assets that are technically ACTIVE but belong to a DELETED session."""
        from app.models.session import Session

        async with database_service.get_session_maker() as db:
            # Find assets where Asset is NOT deleted but its Session IS deleted
            stmt = (
                select(Asset.id)
                .join(Session, Asset.session_id == Session.id)
                .where(
                    Asset.deleted_at.is_(None),
                    Session.deleted_at.is_not(None)
                )
            )
            orphaned_ids = [row[0] for row in (await db.execute(stmt)).all()]

        if not orphaned_ids:
            return 0

        logger.info(f"[CleanupReconciler] Found {len(orphaned_ids)} orphaned assets in deleted sessions. Reaping...")
        
        cleaned = 0
        for asset_id in orphaned_ids:
            try:
                await self.cleanup_asset(asset_id, reason="Orphaned session asset reconciliation")
                cleaned += 1
            except Exception as e:
                logger.warning(f"[CleanupReconciler] Orphaned asset reap failed for {asset_id}: {e}")
        
        return cleaned

    async def _resolve_asset_scope(self, asset_id: UUID, *, include_related_assets: bool) -> list[UUID]:
        async with database_service.get_session_maker() as db:
            root = await db.get(Asset, asset_id)
            if not root:
                return []

            asset_ids = {root.id}
            if include_related_assets:
                stmt = select(Asset.id).where(
                    Asset.session_id == root.session_id,
                    sa.or_(
                        Asset.parent_asset_id == root.id,
                        Asset.root_asset_id == root.id,
                        Asset.container_asset_id == root.id,
                    ),
                )
                asset_ids.update(row[0] for row in (await db.execute(stmt)).all())

            return list(asset_ids)

    async def _revoke_asset_processing(self, asset_ids: Iterable[UUID], *, reason: str) -> None:
        from app.services.tasks.service import task_service

        for asset_id in asset_ids:
            try:
                await task_service.cancel_active_preprocess_tasks_for_asset(
                    asset_id,
                    reason=reason,
                )
            except Exception as e:
                logger.warning(f"[Cleanup] Active preprocess revoke failed for asset {asset_id}: {e}")

        async with database_service.get_session_maker() as db:
            stmt = select(Asset.id, Asset.created_by_task_id, Asset.status).where(Asset.id.in_(list(asset_ids)))
            rows = (await db.execute(stmt)).all()

        for asset_id, task_id, status in rows:
            if not task_id:
                continue
            if status != AssetStatus.PROCESSING:
                continue
            try:
                await task_service.cancel_task_for_deleted_asset(task_id, reason=reason)
            except Exception as e:
                logger.warning(f"[Cleanup] Root task revoke failed for asset {asset_id}, task {task_id}: {e}")

    async def _soft_delete_assets(self, asset_ids: Iterable[UUID]) -> CleanupSummary:
        asset_ids = list(dict.fromkeys(asset_ids))
        if not asset_ids:
            return CleanupSummary(asset_ids=[], storage_paths=[])

        async with database_service.get_session_maker() as db:
            assets = await self._load_assets_for_cleanup(db, asset_ids)
            if not assets:
                return CleanupSummary(asset_ids=[], storage_paths=[])

            summary = self._build_cleanup_summary(assets)
            user_id = assets[0].user_id if assets else None

            now = datetime.now(timezone.utc)
            await db.execute(delete(Upload).where(Upload.asset_id.in_(asset_ids)))
            await db.execute(
                sa.update(AssetFile)
                .where(AssetFile.asset_id.in_(asset_ids))
                .values(deleted_at=now, status=AssetFileStatus.PURGED)
            )
            await db.execute(
                sa.update(Asset)
                .where(Asset.id.in_(asset_ids))
                .values(deleted_at=now, status=AssetStatus.CANCELLED, updated_at=now)
            )
            from app.models.visualization import MapConfig
            await db.execute(
                sa.update(MapConfig)
                .where(MapConfig.asset_id.in_(asset_ids), MapConfig.deleted_at.is_(None))
                .values(deleted_at=now)
            )
            await db.commit()

            if user_id:
                from app.services.assets.service import asset_service

                await asset_service.publish_storage_update(user_id)

        try:
            from app.services.exports.service import export_service
            from app.services.database import database_service as _db_svc

            async with _db_svc.get_session_maker() as exp_db:
                await export_service.expire_asset_exports(exp_db, asset_ids)
        except Exception as e:
            logger.warning(f"[Cleanup] Failed to expire exports for assets {asset_ids}: {e}")

        return summary

    async def _load_assets_for_cleanup(self, db, asset_ids: Iterable[UUID]) -> list[Asset]:
        asset_ids = list(dict.fromkeys(asset_ids))
        if not asset_ids:
            return []

        stmt = (
            select(Asset)
            .where(Asset.id.in_(asset_ids))
            .options(selectinload(Asset.files), selectinload(Asset.uploads))
        )
        return (await db.execute(stmt)).scalars().all()

    def _build_cleanup_summary(self, assets: Iterable[Asset]) -> CleanupSummary:
        cleanup_paths: dict[str, dict] = {}
        asset_ids: list[UUID] = []

        for asset in assets:
            asset_has_cleanup_work = False

            for asset_file in asset.files:
                if asset_file.storage_path:
                    asset_has_cleanup_work = True
                    cleanup_paths.setdefault(
                        asset_file.storage_path,
                        {"storage_path": asset_file.storage_path, "filename": asset_file.filename},
                    )

            for upload in asset.uploads:
                if upload.object_name:
                    asset_has_cleanup_work = True
                    cleanup_paths.setdefault(
                        upload.object_name,
                        {"storage_path": upload.object_name, "filename": upload.filename},
                    )

            if asset_has_cleanup_work:
                asset_ids.append(asset.id)

        return CleanupSummary(
            asset_ids=list(dict.fromkeys(asset_ids)),
            storage_paths=list(cleanup_paths.values()),
        )

    def _enqueue_storage_cleanup(self, owner_id: UUID, summary: CleanupSummary) -> None:
        if not summary.storage_paths:
            return
        try:
            celery_app.send_task(
                "cleanup_asset_storage_task",
                args=[str(owner_id), summary.storage_paths],
            )
            logger.info(
                f"[Cleanup] Queued storage cleanup for {owner_id} "
                f"({len(summary.storage_paths)} files)"
            )
        except Exception as e:
            logger.warning(f"[Cleanup] Failed to dispatch storage cleanup for {owner_id}: {e}")


asset_cleanup_service = AssetCleanupService()
