"""BaseExecutor - Abstract interface for execution backends.

Executors are DUMB dispatchers. They only know how to send a payload
to their backend (Celery queue, Cloud Run job).

All orchestration logic (DB entry, SSE publish) lives in the dispatcher
layer (dispatcher.py), NOT here.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from typing import Optional, TYPE_CHECKING, Dict
import threading

from app.core.logging import logger
from app.models.task import TaskExecutor

if TYPE_CHECKING:
    pass

# --- Exceptions ---

class ExecutorError(Exception):
    """Base exception for executor errors."""
    pass


class DispatchError(ExecutorError):
    """Raised when task dispatch fails."""
    pass


class TaskNotFoundError(ExecutorError):
    """Raised when a task cannot be found."""
    pass


class DataValidationError(ValueError):
    """Raised for user-facing, data validation errors."""

    failure_code = "DATA_VALIDATION"

# --- Registry ---

class ExecutorRegistry:
    """Registry for pluggable execution backends (Celery, Cloud Run, etc)."""

    _executors: Dict[TaskExecutor, BaseExecutor] = {}
    _default: TaskExecutor = TaskExecutor.CLOUD_RUN
    _lock = threading.RLock()

    @classmethod
    def register(cls, executor_type: TaskExecutor, executor: BaseExecutor) -> None:
        with cls._lock:
            cls._executors[executor_type] = executor

    @classmethod
    def unregister(cls, executor_type: TaskExecutor) -> None:
        with cls._lock:
            cls._executors.pop(executor_type, None)

    @classmethod
    def get(cls, executor_type: Optional[TaskExecutor | str] = None) -> BaseExecutor:
        with cls._lock:
            if not cls._executors:
                try:
                    from app.core.tool_registry import initialize_executors
                    initialize_executors()
                except Exception as e:
                    logger.error(f"ExecutorRegistry: auto-initialize failed: {e}")
            key = executor_type or cls._default

            # Handle string input (from DB model)
            if isinstance(key, str):
                try:
                    key = TaskExecutor(key)
                except ValueError:
                    raise ExecutorError(f"Unknown executor type string: {key}")

            if key not in cls._executors:
                raise ExecutorError(
                    f"Executor '{key.value}' not registered. "
                    f"Available: {[e.value for e in cls._executors.keys()]}"
                )
            return cls._executors[key]

    @classmethod
    def set_default(cls, executor_type: TaskExecutor) -> None:
        with cls._lock:
            cls._default = executor_type

    @classmethod
    def get_default(cls) -> TaskExecutor:
        with cls._lock:
            return cls._default

    @classmethod
    def is_registered(cls, executor_type: TaskExecutor) -> bool:
        with cls._lock:
            return executor_type in cls._executors

# --- Base Classes ---

class BaseExecutor(ABC):
    """Abstract base class for all execution backends."""

    @abstractmethod
    async def send(self, payload_json: str) -> str:
        """Send a serialized payload to the backend for execution."""
        pass

    @abstractmethod
    async def revoke(self, external_id: str) -> None:
        """Revoke or cancel a running task."""
        pass

    async def get_runtime_status(self, external_id: str) -> Optional[str]:
        """Best-effort: return the backend's terminal runtime status if known.

        Returns a task status string such as SUCCESS, FAILURE, or CANCELLED when
        the executor can answer reliably, or None when the backend does not expose
        a terminal-state probe for this execution type.
        """
        return None

    async def is_terminal(self, external_id: str) -> Optional[bool]:
        """Compatibility helper for callers that only need a yes/no answer."""
        status = await self.get_runtime_status(external_id)
        if status is None:
            return None
        return True

    async def get_failure_code(self, external_id: str) -> Optional[str]:
        """Best-effort: query the backend to determine why an execution failed.

        Returns a failure_code string (e.g. "OOM", "DISK_SPACE") or None if unknown.
        Used by the zombie reaper to recover terminal failure classes when the
        runner never got to call state.finalize().
        """
        return None

    async def health_check(self) -> bool:
        """Check if the executor backend is healthy."""
        return True


class BaseGCPExecutor(BaseExecutor):
    """Base class for executors that interact with Google Cloud Platform."""

    def __init__(self, project_id: Optional[str] = None, location: str = "us-central1"):
        import google.auth

        self.project_id = project_id
        self.location = location

        # google.auth.default() picks up GOOGLE_APPLICATION_CREDENTIALS (local key file)
        # or the GCE/Cloud Run metadata server (prod VM) — same code, works everywhere.
        creds, detected_project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.credentials = creds
        if not self.project_id:
            self.project_id = detected_project

        if not self.project_id:
            logger.warning(f"{self.__class__.__name__}: No GCP Project ID detected.")

    def _get_standard_env_vars(self, payload_dict: dict) -> dict:
        """Helper to build the standard environment manifest for all GCP workers."""
        from app.core.config import settings
        from pathlib import Path

        config = payload_dict.get("config", {})
        memory_mib = config.get("memory_mib", 4096)
        gdal_cache = int(memory_mib * settings.execution.gdal_cache_max_ratio)
        vector_tiles = settings.vector_tiles
        internal_api_base_url = settings.app.internal_api_base_url
        try:
            marker = Path("/app/.batch_internal_api_base_url")
            if marker.exists():
                marker_value = marker.read_text(encoding="utf-8").strip()
                if marker_value:
                    internal_api_base_url = marker_value
        except Exception as exc:
            logger.warning("batch_internal_api_base_url_marker_read_failed", error=str(exc))

        return {
            "API_BASE_URL": internal_api_base_url,
            "INTERNAL_API_BASE_URL": internal_api_base_url,
            "INTERNAL_TASK_UPDATE_TOKEN": settings.auth.internal_task_update_token,
            "GCS_BUCKET": settings.storage.gcs_bucket,
            # Batch VMs should use their attached service account via ADC.
            # The local .env points at a host/container-only key path that does
            # not exist on Batch workers, so explicitly mask it for remote jobs.
            "GCS_KEY_PATH": "",
            "GCS_SERVICE_ACCOUNT_JSON": "",
            "GOOGLE_APPLICATION_CREDENTIALS": "",
            "GCP_PROJECT_ID": self.project_id,
            "APP_ENV": settings.ENVIRONMENT.value,
            "TAVILY_API_KEY": settings.ai.tavily_api_key,
            "GDAL_CACHEMAX": str(gdal_cache),
            "GDAL_NUM_THREADS": str(settings.execution.gdal_num_threads),
            "CHECK_DISK_FREE_SPACE": str(settings.execution.check_disk_free_space),
            "VECTOR_TILE_ENGINE": vector_tiles.engine,
            "VECTOR_TILE_DUCKDB_ENABLED": str(vector_tiles.duckdb_enabled).lower(),
            "VECTOR_TILE_PMTILES_ENABLED": str(vector_tiles.pmtiles_enabled).lower(),
            "VECTOR_TILE_DUAL_WRITE": str(vector_tiles.dual_write).lower(),
            "VECTOR_TILE_DUCKDB_CACHE_TTL_SECONDS": str(vector_tiles.duckdb_cache_ttl_seconds),
            "VECTOR_TILE_DUCKDB_L1_TTL_SECONDS": str(vector_tiles.duckdb_l1_ttl_seconds),
            "VECTOR_TILE_DUCKDB_LOCK_TIMEOUT_SECONDS": str(vector_tiles.duckdb_lock_timeout_seconds),
            "VECTOR_TILE_DUCKDB_COALESCE_WAIT_SECONDS": str(vector_tiles.duckdb_coalesce_wait_seconds),
            "VECTOR_TILE_DUCKDB_CACHE_POLL_INTERVAL_SECONDS": str(vector_tiles.duckdb_cache_poll_interval_seconds),
            "VECTOR_TILE_DUCKDB_REDIS_LOCK_TTL_SECONDS": str(vector_tiles.duckdb_redis_lock_ttl_seconds),
            "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_ENABLED": str(vector_tiles.duckdb_runtime_local_cache_enabled).lower(),
            "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_DIR": vector_tiles.duckdb_runtime_local_cache_dir,
            "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_WAIT_SECONDS": str(vector_tiles.duckdb_runtime_local_cache_wait_seconds),
            "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_RESOLVE_CONCURRENCY": str(
                vector_tiles.duckdb_runtime_local_cache_resolve_concurrency
            ),
            "VECTOR_TILE_DUCKDB_EMPTY_TILE_MODE": vector_tiles.duckdb_empty_tile_mode,
            "VECTOR_TILE_CACHE_SCHEMA_VERSION": vector_tiles.cache_schema_version,
            "VECTOR_TILE_STORAGE_LAYOUT": vector_tiles.storage_layout,
            "VECTOR_DELTA_LAYER_ENABLED": str(vector_tiles.delta_layer_enabled).lower(),
            "VECTOR_DELTA_COMPACTION_MAX_EDIT_RATIO": str(vector_tiles.delta_compaction_max_edit_ratio),
            "VECTOR_DELTA_COMPACTION_MAX_BYTES": str(vector_tiles.delta_compaction_max_bytes),
            "VECTOR_TILE_PARQUET_COMPRESSION": vector_tiles.parquet_compression,
            "VECTOR_TILE_PARQUET_COMPRESSION_LEVEL": str(vector_tiles.parquet_compression_level),
            "VECTOR_TILE_PARQUET_ROW_GROUP_SIZE": str(vector_tiles.parquet_row_group_size),
            "VECTOR_TILE_PARTITION_SPLIT_THRESHOLD_BYTES": str(vector_tiles.partition_split_threshold_bytes),
            "VECTOR_TILE_PARTITION_MAX_FEATURES_PER_FILE": str(vector_tiles.partition_max_features_per_file),
            "VECTOR_TILE_PARTITION_TARGET_BYTES": str(vector_tiles.partition_target_bytes),
            "VECTOR_TILE_SINGLE_RUNTIME_MAX_BYTES": str(vector_tiles.single_runtime_max_bytes),
            "VECTOR_TILE_SINGLE_RUNTIME_MAX_FEATURES": str(vector_tiles.single_runtime_max_features),
            "VECTOR_TILE_SINGLE_RUNTIME_ROW_GROUP_SIZE": str(vector_tiles.single_runtime_row_group_size),
            "VECTOR_TILE_MVT_EXTENT": str(vector_tiles.mvt_extent),
            "VECTOR_TILE_LOW_ZOOM_BUFFER": str(vector_tiles.low_zoom_buffer),
            "VECTOR_TILE_MID_ZOOM_BUFFER": str(vector_tiles.mid_zoom_buffer),
            "VECTOR_TILE_HIGH_ZOOM_BUFFER": str(vector_tiles.high_zoom_buffer),
        }
