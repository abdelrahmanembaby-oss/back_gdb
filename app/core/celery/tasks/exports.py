"""Celery tasks for export lifecycle management."""

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.utils.general import run_async


@celery_app.task(name="expire_stale_exports")
def expire_stale_exports_task():
    """Mark expired exports and delete their GCS files. Also fails stuck PENDING/PROCESSING exports."""
    from app.services.exports.service import export_service
    from app.services.database import database_service

    async def _run():
        async with database_service.get_session_maker() as db:
            expired = await export_service.expire_stale_exports(db)
            if expired:
                logger.info(f"expire_stale_exports: marked {expired} exports as expired")
            failed = await export_service.fail_stale_pending_exports(db)
            if failed:
                logger.info(f"expire_stale_exports: marked {failed} stuck exports as failed")

    run_async(_run())


@celery_app.task(name="expire_orphaned_exports")
def expire_orphaned_exports_task():
    """Expire READY exports whose session was deleted but cleanup task never ran (e.g. worker was down)."""
    from app.services.exports.service import export_service
    from app.services.database import database_service

    async def _run():
        async with database_service.get_session_maker() as db:
            count = await export_service.expire_orphaned_exports(db)
            if count:
                logger.info(f"expire_orphaned_exports: cleared {count} stuck exports")

    run_async(_run())
