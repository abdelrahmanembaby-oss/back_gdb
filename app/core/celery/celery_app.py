import ssl
import tempfile
from pathlib import Path
import kombu.serialization
from celery import Celery
from app.core.config import settings
from app.core.logging import logger
from app.utils.serialization import json_dumps, json_loads
from celery.signals import worker_ready, worker_init, worker_process_init

# 🚀 Industrial Standard: Register Centralized Serializer for Task Transport
# This ensures UUIDs are converted to strings for transport and 
# decoded back to real UUID objects before the task starts.
kombu.serialization.register(
    'griid_json',
    json_dumps,
    json_loads,
    content_type='application/x-griid-json',
    content_encoding='utf-8'
)

celery_app = Celery(
    "griidai_tasks",
    broker=settings.async_tasks.celery_broker_url,
    backend=settings.async_tasks.celery_result_backend,
)

# Base configuration
celery_conf = {
    "task_serializer": "griid_json",
    "result_serializer": "griid_json",
    "accept_content": ["griid_json"],
    "timezone": "US/Eastern",
    "enable_utc": True,
    "acks_late": True,
    "reject_on_worker_lost": True,
    "broker_transport_options": {"visibility_timeout": settings.async_tasks.celery_visibility_timeout},
    "worker_hijack_root_logger": False,
    "worker_prefetch_multiplier": 1,
    "worker_max_memory_per_child": settings.async_tasks.celery_worker_max_memory_per_child,
    "worker_max_tasks_per_child": settings.async_tasks.celery_worker_max_tasks_per_child,
    "result_expires": settings.async_tasks.celery_result_expires,
    "task_ignore_result": True,
    "task_default_queue": "light",
    "beat_schedule_filename": str(Path(tempfile.gettempdir()) / "celerybeat-schedule"),
}

# Add SSL support for rediss://
if settings.async_tasks.redis_url.startswith("rediss://"):
    ssl_conf = {"ssl_cert_reqs": ssl.CERT_NONE}
    celery_conf["broker_use_ssl"] = ssl_conf
    celery_conf["redis_backend_use_ssl"] = ssl_conf

celery_app.conf.update(celery_conf)

celery_app.conf.beat_schedule = {
    "cleanup-zombies": {
        "task": "cleanup_zombie_tasks",
        "schedule": settings.async_tasks.zombie_task_check_interval,
    },
    "reconcile-pending-ingest-scouts": {
        "task": "reconcile_pending_ingest_scouts",
        "schedule": 300.0,
    },
    "reconcile-asset-cleanup": {
        "task": "reconcile_asset_cleanup_state",
        "schedule": 600.0,
    },
    "cleanup-auth-sessions": {
        "task": "cleanup_expired_sessions_task",
        "schedule": 3600.0,
    },
    "process-referrals": {
        "task": "process_referrals_task",
        "schedule": 3600.0,
    },
    "expire-stale-exports": {
        "task": "expire_stale_exports",
        "schedule": 3600.0,
    },
    "expire-orphaned-exports": {
        "task": "expire_orphaned_exports",
        "schedule": 3600.0,
    },
}


@worker_init.connect
def worker_started(**kwargs):
    from app.services.storage.gcs_auth import configure_gcs_auth
    logger.info("Celery worker is starting...")
    configure_gcs_auth()


@worker_ready.connect
def worker_ready(**kwargs):
    logger.info("Celery worker is ready and connected to broker")

@worker_process_init.connect
def worker_process_started(**kwargs):
    from app.services.duckdb_service import duckdb_service
    logger.info("Celery worker process init: resetting DuckDB connections")
    duckdb_service.reset_connections("celery worker_process_init")


# Import tasks to register them with Celery
import app.core.celery.tasks  # noqa: F401, E402
