"""Celery tasks for system maintenance and storage cleanup."""

from pathlib import Path
from uuid import UUID
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from app.core.celery.celery_app import celery_app
from app.core.config import CHECKPOINT_TABLES, settings
from app.core.logging import logger
from app.models.files import Asset, AssetFile, AssetFileStatus, AssetStatus
from app.models.task import Task
from app.constants.task_status import ACTIVE_STATUSES
from app.services.database import database_service
from app.utils.files import delete_session_folder
from app.utils.general import run_async


@celery_app.task(
    name="cleanup_session_storage_task",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
def cleanup_session_storage_task(self, session_id: str):
    """Background task to clean up session storage and soft-delete DB records.

    Runs async after session deletion to avoid lock contention with concurrent
    reap_task_tree transactions that may hold locks on Asset rows.
    """
    logger.info(f"Maintenance: Cleaning up storage for session {session_id}")

    # 1. Soft-delete Assets/Files/Uploads via centralized cleanup policy.
    try:
        async def _cleanup_assets():
            from app.services.assets.cleanup import asset_cleanup_service

            await asset_cleanup_service.cleanup_session_assets(
                session_id,
                reason="Session deleted",
                enqueue_storage_cleanup=False,
            )

        run_async(_cleanup_assets())
    except Exception as e:
        logger.error(f"Failed to clean assets for session {session_id}: {e}")
        raise

    # 2. Mark all session exports as expired and soft-delete MapConfigs (GCS prefix already deleted above).
    try:
        async def _expire_exports():
            from app.services.exports.service import export_service
            from app.services.database import database_service as _db

            async with _db.get_session_maker() as db:
                count = await export_service.expire_session_exports(db, session_id)
                if count:
                    logger.info(f"Maintenance: Marked {count} exports as expired for session {session_id}")

        run_async(_expire_exports())
    except Exception as e:
        logger.warning(f"Failed to expire exports for session {session_id}: {e}")

    try:
        async def _soft_delete_map_configs():
            from datetime import datetime, timezone
            from uuid import UUID
            import sqlalchemy as _sa
            from app.models.visualization import MapConfig
            from app.services.database import database_service as _db

            async with _db.get_session_maker() as db:
                result = await db.execute(
                    _sa.update(MapConfig)
                    .where(
                        MapConfig.session_id == UUID(session_id),
                        MapConfig.deleted_at.is_(None),
                    )
                    .values(deleted_at=datetime.now(timezone.utc))
                )
                await db.commit()
                if result.rowcount:
                    logger.info(f"Maintenance: Soft-deleted {result.rowcount} map configs for session {session_id}")

        run_async(_soft_delete_map_configs())
    except Exception as e:
        logger.warning(f"Failed to soft-delete map configs for session {session_id}: {e}")

    # 3. Delete LangGraph checkpoint rows for this session.
    # Done here (not in the HTTP handler) to avoid blocking on checkpoint table locks
    # held by running/requeued agent tasks. autoretry handles transient lock timeouts.
    try:
        async def _delete_checkpoints():
            from app.services.database import database_service
            from app.core.config import settings
            from sqlalchemy import delete, table, column, text

            async with database_service.get_session_maker() as db:
                async with db.begin():
                    await db.execute(text("SET LOCAL lock_timeout = '10s'"))
                    for table_name in CHECKPOINT_TABLES:
                        await db.execute(
                            delete(table(table_name)).where(column("thread_id") == session_id)
                        )

        run_async(_delete_checkpoints())
    except Exception as e:
        logger.error(f"Failed to delete checkpoints for session {session_id}: {e}")
        raise  # Trigger autoretry (configured with retry_backoff=True, max_retries=3)

    # 3. Always attempt Local Folder cleanup
    try:
        delete_session_folder(session_id)
        logger.info(f"Local storage checked/cleaned for session {session_id}")
    except Exception as e:
        logger.error(f"Failed to delete local folder for session {session_id}: {e}")

    # 2. Always attempt GCS Prefix cleanup if a bucket is configured
    bucket_name = getattr(settings.storage, "gcs_bucket", None)
    if bucket_name:
        try:
            from app.services.storage.factory import get_storage_provider

            storage_provider = get_storage_provider()

            # Ensure we are using the GCS client
            if hasattr(storage_provider, "client"):
                bucket = storage_provider.client.bucket(bucket_name)

                # Collect blobs under both old ({session_id}/) and new (sessions/{session_id}/)
                # path formats to handle existing sessions created before the path restructure.
                old_prefix = f"{session_id}/"
                new_prefix = f"sessions/{session_id}/"
                blobs = list(bucket.list_blobs(prefix=old_prefix)) + list(bucket.list_blobs(prefix=new_prefix))

                # Also check for a placeholder object named exactly session_id (no slash)
                placeholder = bucket.get_blob(session_id)
                if placeholder:
                    blobs.append(placeholder)

                if blobs:
                    # Batch delete is much faster
                    bucket.delete_blobs(blobs)
                    logger.info(f"GCS storage cleaned up for session {session_id} ({len(blobs)} objects deleted)")
                else:
                    logger.debug(f"No GCS objects found for session {session_id}")


        except Exception as e:
            logger.error(f"GCS cleanup attempt failed for session {session_id}: {e}")
    else:
        logger.debug("No GCS_BUCKET configured, skipping cloud cleanup attempt")


@celery_app.task(
    name="cleanup_asset_storage_task",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
def cleanup_asset_storage_task(self, asset_id: str, files: list[dict]):
    """Background task to delete asset files from storage after DB soft-delete."""
    bucket_name = getattr(settings.storage, "gcs_bucket", None)
    if not bucket_name:
        logger.debug("No GCS_BUCKET configured, skipping asset storage cleanup")
        return "No bucket configured"

    from app.services.storage.factory import get_storage_provider
    from app.utils.file_handling import is_directory_asset

    storage_provider = get_storage_provider()
    bucket = bucket_name

    finalized_paths: set[str] = set()
    deleted = 0
    for item in files or []:
        storage_path = item.get("storage_path")
        filename = item.get("filename")
        if not storage_path:
            continue
        try:
            if is_directory_asset(Path(filename or "")):
                prefix = f"{storage_path}/"
                keys = run_async(storage_provider.list_objects(bucket, prefix))
                if keys:
                    run_async(storage_provider.delete_objects(bucket, keys))
            run_async(storage_provider.delete_file(bucket, storage_path))
            finalized_paths.add(storage_path)
            deleted += 1
        except FileNotFoundError:
            logger.debug(f"[DeleteAssetTask] Storage path already absent for {storage_path}")
            finalized_paths.add(storage_path)
            deleted += 1
        except Exception as e:
            logger.warning(f"[DeleteAssetTask] GCS delete failed for {storage_path}: {e}")

    if finalized_paths:
        async def _finalize_asset_file_cleanup() -> None:
            async with database_service.get_session_maker() as db:
                await db.execute(
                    sa.update(AssetFile)
                    .where(
                        AssetFile.asset_id == UUID(asset_id),
                        AssetFile.storage_path.in_(sorted(finalized_paths)),
                    )
                    .values(storage_path="")
                )
                await db.commit()

        run_async(_finalize_asset_file_cleanup())

    msg = f"Asset {asset_id} storage cleanup complete ({deleted} objects deleted)"
    logger.info(msg)
    return msg


@celery_app.task(
    name="purge_manifest_stale_paths_task",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
def purge_manifest_stale_paths_task(self, storage_paths: list[str]):
    """Background task to delete stale GCS paths after manifest sync."""
    bucket_name = getattr(settings.storage, "gcs_bucket", None)
    if not bucket_name:
        logger.debug("No GCS_BUCKET configured, skipping manifest stale-path cleanup")
        return "No bucket configured"

    from app.services.storage.factory import get_storage_provider

    storage_provider = get_storage_provider()
    bucket = bucket_name

    deleted = 0
    for storage_path in storage_paths or []:
        if not storage_path:
            continue
        try:
            run_async(storage_provider.delete_file(bucket, storage_path))
            deleted += 1
        except FileNotFoundError:
            logger.debug(f"[ManifestPurge] Storage path already absent for {storage_path}")
            deleted += 1
        except Exception as e:
            logger.warning(f"[ManifestPurge] GCS delete failed for {storage_path}: {e}")

    msg = f"Manifest stale-path cleanup complete ({deleted} objects deleted)"
    logger.info(msg)
    return msg


@celery_app.task(name="cleanup_zombie_tasks")
def cleanup_zombie_tasks():
    """Background maintenance task to find and fail tasks that have lost contact.

    Runs via Celery Beat.
    """
    from app.services.tasks.service import task_service

    async def run_cleanup():
        return await task_service.cleanup_zombie_tasks(
            threshold_minutes=settings.async_tasks.zombie_task_threshold_minutes
        )

    run_async(run_cleanup())
    return "Zombie cleanup completed"


@celery_app.task(name="reconcile_pending_ingest_scouts")
def reconcile_pending_ingest_scouts():
    """Re-dispatch scout for assets durably marked pending_ingest but not progressing."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.core.celery.tasks.assets import scout_asset_task

    grace_period = timedelta(minutes=5)
    cutoff = datetime.now(timezone.utc) - grace_period

    async def run_reconcile():
        redispatched = 0
        skipped_no_original = 0
        skipped_active_work = 0

        async with database_service.get_session_maker() as db:
            stmt = (
                select(Asset)
                .where(
                    Asset.status == AssetStatus.PENDING_INGEST.value,
                    Asset.deleted_at.is_(None),
                    Asset.updated_at < cutoff,
                )
                .options(selectinload(Asset.files))
            )
            assets = (await db.execute(stmt)).scalars().all()

            for asset in assets:
                original = next(
                    (
                        f for f in (asset.files or [])
                        if f.purpose == "original"
                        and f.status == AssetFileStatus.ACTIVE
                        and f.deleted_at is None
                        and f.storage_path
                    ),
                    None,
                )
                if original is None:
                    skipped_no_original += 1
                    logger.info(
                        "[PendingIngestReconciler] Skipping asset %s: no active original file",
                        asset.id,
                    )
                    continue

                active_task_stmt = select(Task.id).where(
                    Task.session_id == asset.session_id,
                    Task.status.in_(list(ACTIVE_STATUSES)),
                    Task.details.contains({"args": {"asset_id": str(asset.id)}}),
                )
                if (await db.execute(active_task_stmt)).scalars().first():
                    skipped_active_work += 1
                    logger.info(
                        "[PendingIngestReconciler] Skipping asset %s: active task already exists",
                        asset.id,
                    )
                    continue

                scout_asset_task.delay(str(asset.id))
                redispatched += 1
                logger.warning(
                    "[PendingIngestReconciler] Re-dispatched scout for asset %s stuck in pending_ingest",
                    asset.id,
                )

        return {
            "redispatched": redispatched,
            "skipped_no_original": skipped_no_original,
            "skipped_active_work": skipped_active_work,
        }

    result = run_async(run_reconcile())
    return f"Pending ingest scout reconciliation completed: {result}"


@celery_app.task(name="reconcile_asset_cleanup_state")
def reconcile_asset_cleanup_state():
    """Periodic fallback to converge deleted/failed asset cleanup state."""
    from app.services.assets.cleanup import asset_cleanup_service

    async def run_reconcile():
        return await asset_cleanup_service.reconcile_deleted_asset_residue()

    result = run_async(run_reconcile())
    return f"Asset cleanup reconciliation completed: {result}"


@celery_app.task(name="cleanup_expired_sessions_task")
def cleanup_expired_sessions_task():
    """Background task to purge expired or revoked auth sessions."""
    from app.services.session_service import session_service
    
    async def run_cleanup():
        return await session_service.cleanup_expired_sessions()
        
    count = run_async(run_cleanup())
    return f"Purged {count} sessions"


@celery_app.task(name="process_referrals_task")
def process_referrals_task():
    """Background task to process referral qualifications and issue rewards.
    
    Runs periodically via Celery Beat.
    """
    from app.services.referral_service import referral_service

    # Global lock for the referral sweep. Keeps Beat catch-up behavior while
    # preventing overlapping runs from double-processing rewards/expiry.
    referral_lock_id = 85241021
    
    async def run_process():
        async with database_service.get_session_maker() as db:
            lock_res = await db.execute(
                sa.text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": referral_lock_id},
            )
            lock_acquired = bool(lock_res.scalar())

            if not lock_acquired:
                logger.info("[ReferralProcessor] Skipping run; advisory lock is already held")
                return "Referral processing skipped; lock held"

            try:
                # 1. Check for users joined > 48h ago and mark as qualified
                await referral_service.process_qualifications()

                # 2. Check for qualified referrals and issue rewards (ledger entries)
                await referral_service.issue_rewards()

                # 3. Reclaim expired credits
                await referral_service.process_credit_expiry()
            finally:
                await db.execute(
                    sa.text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": referral_lock_id},
                )

    result = run_async(run_process())
    return result or "Referral processing completed"


@celery_app.task(
    name="reap_task_tree",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
def reap_task_tree(self, task_id: str):
    """Background task to run TaskReaper for a task tree."""
    from app.services.tasks.reaper import task_reaper
    logger.info(f"Maintenance: Reaping task tree {task_id}")

    async def run_reap():
        return await task_reaper.reap(UUID(task_id))

    run_async(run_reap())

    return f"Reaped task tree {task_id}"
