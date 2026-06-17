"""Celery tasks for asset processing and metadata discovery."""

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.utils.general import run_async


@celery_app.task(
    name="scout_asset_task",
    bind=True,
    autoretry_for=(IOError, ConnectionError, OSError),
    retry_backoff=True,
    max_retries=6,  # covers GCS readability wait (previously verify_asset_ingest_task's job)
)
def scout_asset_task(self, asset_id: str):
    """Verify GCS readability, scout asset metadata, and dispatch preprocessing.

    This is a 'Ghost Task' — no Task DB record is created.
    IOError from GCS/VSI checks is retried with backoff up to 6 times.
    All other exceptions fail immediately.
    """
    from app.services.assets.service import asset_service
    from app.services.database import database_service
    from app.models.files import AssetStatus

    logger.info(f"GhostTask: Starting scout for asset {asset_id}")

    async def _run():
        # Step 1: Verify GCS readability and transition asset to SCOUTING
        ready = await asset_service.verify_asset_ingest_readiness(asset_id)
        if not ready:
            logger.info(f"GhostTask: Asset {asset_id} no longer needs ingest verification, skipping scout")
            return

        # Step 2: Scout metadata
        report = await asset_service.scout_asset_metadata(asset_id, apply_changes=True)
        if report.suggested_status == AssetStatus.FAILED:
            from app.services.assets.cleanup import asset_cleanup_service
            await asset_cleanup_service.handle_ingest_failure(
                asset_id,
                reason="Scout reported fatal ingest failure",
                mark_failed=False,
            )
            return

        # Step 3: Dispatch preprocessing
        async with database_service.get_session_maker() as db:
            await asset_service.dispatch_preprocess_if_needed(db, asset_id)

    async def _mark_failed(reason: str):
        from app.services.assets.cleanup import asset_cleanup_service
        try:
            await asset_cleanup_service.handle_ingest_failure(
                asset_id,
                reason=f"Scout ghost task failed: {reason}",
                mark_failed=True,
            )
        except Exception:
            pass

    try:
        run_async(_run())
        logger.info(f"GhostTask: Scout complete for asset {asset_id}")
    except IOError as e:
        if self.request.retries >= self.max_retries:
            logger.error(f"GhostTask: Scout exhausted retries for {asset_id}, marking FAILED")
            run_async(_mark_failed(str(e)))
            return
        logger.warning(
            f"GhostTask: Scout transient error for {asset_id} (attempt {self.request.retries + 1}): {e}"
        )
        raise
    except Exception as e:
        if "not found" in str(e).lower():
            logger.info(f"GhostTask: Asset {asset_id} no longer exists; skipping")
            return
        logger.error(f"GhostTask: Scout failed for asset {asset_id}: {e}")
        run_async(_mark_failed(str(e)))
        raise
