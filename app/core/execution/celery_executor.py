"""CeleryExecutor - Celery-based execution backend.

This executor sends payloads to a Celery worker queue.
"""

import asyncio

from .base import BaseExecutor
from app.core.celery.celery_app import celery_app
from app.core.logging import logger

class CeleryExecutor(BaseExecutor):
    """Executor that dispatches tasks to a Celery worker."""

    async def send(self, payload_json: str) -> str:
        """Dispatch the payload to the Celery worker."""
        try:
            # send_task() is a synchronous broker write — run off the event loop.
            result = await asyncio.to_thread(
                celery_app.send_task, "execute_tool_task", [payload_json]
            )
            logger.info(
                "celery_executor_dispatched_task",
                extra={
                    "external_id": result.id,
                    "status": result.status
                }
            )
            return result.id

        except Exception as e:
            logger.error(f"CeleryExecutor: Failed to dispatch task: {e}")
            raise RuntimeError(f"Celery task dispatch failed: {e}")

    async def revoke(self, external_id: str) -> None:
        """Revoke a Celery task."""
        try:
            await asyncio.to_thread(celery_app.control.revoke, external_id, terminate=True)
            logger.info(f"CeleryExecutor: Cancelled task {external_id}")
        except Exception as e:
            logger.error(f"CeleryExecutor: Failed to revoke task {external_id}: {e}")
