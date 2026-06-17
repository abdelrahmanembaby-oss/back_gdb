"""Celery Tasks Module.

This module exports all Celery tasks for worker registration.
Import tasks here to ensure they are discovered by Celery.
"""

# Import all tasks to register them with Celery
from .maintenance import (
    cleanup_zombie_tasks,
    reconcile_pending_ingest_scouts,
    cleanup_session_storage_task,
    cleanup_asset_storage_task,
    reconcile_asset_cleanup_state,
    cleanup_expired_sessions_task,
    process_referrals_task,
    reap_task_tree,
)
from .assets import scout_asset_task
from .osm_ingest import ingest_osm_layer_task

from .imagery_ingest import ingest_imagery_task
from .email import send_email_task
from .runner import execute_tool_task
from .exports import expire_stale_exports_task, expire_orphaned_exports_task

__all__ = [
    "cleanup_zombie_tasks",
    "reconcile_pending_ingest_scouts",
    "send_email_task",
    "cleanup_session_storage_task",
    "cleanup_asset_storage_task",
    "reconcile_asset_cleanup_state",
    "execute_tool_task",
    "cleanup_expired_sessions_task",
    "process_referrals_task",
    "reap_task_tree",
    "scout_asset_task",
    "expire_stale_exports_task",
    "expire_orphaned_exports_task",
    "ingest_osm_layer_task",

    "ingest_imagery_task",
]
