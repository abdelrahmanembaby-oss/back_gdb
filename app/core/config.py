"""Application configuration management."""

import os
from enum import Enum

from dotenv import load_dotenv
from app.core.rate_limits import RATE_LIMIT_DEFAULT


class Environment(str, Enum):
    """Application environment types."""

    DEVELOPMENT = "development"
    PREPRODUCTION = "preproduction"
    PRODUCTION = "production"


def get_environment() -> Environment:
    """Get the current environment."""
    match os.getenv("APP_ENV", "development").lower():
        case "production" | "prod":
            return Environment.PRODUCTION
        case "preproduction" | "preprod":
            return Environment.PREPRODUCTION
        case _:
            return Environment.DEVELOPMENT


def load_env_file():
    """Load the first matching environment file without noisy stdout side effects."""
    env = get_environment()
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    env_files = [
        os.path.join(base_dir, f".env.{env.value}.local"),
        os.path.join(base_dir, f".env.{env.value}"),
        os.path.join(base_dir, ".env.local"),
        os.path.join(base_dir, ".env"),
    ]

    for env_file in env_files:
        if os.path.isfile(env_file):
            load_dotenv(dotenv_path=env_file)
            return env_file

    return None


ENV_FILE = load_env_file()

CHECKPOINT_TABLES = (
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoints",
)

VECTOR_TILE_MAX_PROPERTIES = 8


def parse_list_from_env(env_key, default=None):
    """Parse a comma-separated list from an environment variable."""
    value = os.getenv(env_key)
    if not value:
        return default or []

    value = value.strip("\"'")
    if "," not in value:
        return [value]
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_bool_from_env(env_key: str, default: bool = False) -> bool:
    """Parse a boolean environment variable with a conservative default."""
    value = os.getenv(env_key)
    if value is None:
        return default
    return value.strip().lower() in ("true", "1", "t", "yes", "y", "on")


class ExecutionConfig:
    """Execution engine configuration."""

    def __init__(self):
        env = get_environment()

        self.code_execution_timeout = int(os.getenv("CODE_EXECUTION_TIMEOUT", "14400"))
        self.default_batch_machine = os.getenv("DEFAULT_BATCH_MACHINE", "c2d-standard-8")
        self.batch_job_service_account_email = os.getenv("BATCH_JOB_SERVICE_ACCOUNT_EMAIL", "")
        self.batch_runner_image_uri = os.getenv("BATCH_RUNNER_IMAGE_URI", "")
        self.batch_runner_code_overlay_gcs_uri = os.getenv("BATCH_RUNNER_CODE_OVERLAY_GCS_URI", "").strip()
        self.batch_executor_transport = os.getenv("BATCH_EXECUTOR_TRANSPORT", "").strip().lower()
        if self.batch_executor_transport not in ("", "grpc", "rest"):
            self.batch_executor_transport = ""
        self.cloud_run_job_prefix = os.getenv("CLOUD_RUN_JOB_PREFIX", f"griidai-job-{env.value}")
        self.force_celery_executor = os.getenv("FORCE_CELERY_EXECUTOR", "true").lower() in (
            "true",
            "1",
            "t",
            "yes",
        )
        self.vector_preprocess_executor = os.getenv("VECTOR_PREPROCESS_EXECUTOR", "").strip().lower()
        self.vector_preprocess_batch_min_bytes = int(os.getenv("VECTOR_PREPROCESS_BATCH_MIN_BYTES", "0"))
        self.vector_preprocess_batch_machine = os.getenv(
            "VECTOR_PREPROCESS_BATCH_MACHINE",
            self.default_batch_machine,
        )
        self.vector_preprocess_batch_bypass_force_celery = parse_bool_from_env(
            "VECTOR_PREPROCESS_BATCH_BYPASS_FORCE_CELERY",
            False,
        )

        self.gdal_cachemax = int(os.getenv("GDAL_CACHEMAX", "512"))
        self.gdal_num_threads = os.getenv("GDAL_NUM_THREADS", "ALL_CPUS")
        self.gdal_cache_max_ratio = float(os.getenv("GDAL_CACHE_MAX_RATIO", "0.10"))
        self.check_disk_free_space = os.getenv("CHECK_DISK_FREE_SPACE", "FALSE")

        self.omp_num_threads = int(os.getenv("OMP_NUM_THREADS", "1"))
        self.mkl_num_threads = int(os.getenv("MKL_NUM_THREADS", "1"))
        self.openblas_num_threads = int(os.getenv("OPENBLAS_NUM_THREADS", "1"))
        self.numba_num_threads = int(os.getenv("NUMBA_NUM_THREADS", "1"))
        self.veclib_maximum_threads = int(os.getenv("VECLIB_MAXIMUM_THREADS", "1"))

    @property
    def subprocess_env_vars(self) -> dict:
        return {
            "OMP_NUM_THREADS": str(self.omp_num_threads),
            "MKL_NUM_THREADS": str(self.mkl_num_threads),
            "OPENBLAS_NUM_THREADS": str(self.openblas_num_threads),
            "NUMBA_NUM_THREADS": str(self.numba_num_threads),
            "VECLIB_MAXIMUM_THREADS": str(self.veclib_maximum_threads),
            "GDAL_NUM_THREADS": (
                str(self.gdal_num_threads) if isinstance(self.gdal_num_threads, int) else self.gdal_num_threads
            ),
            "GDAL_CACHEMAX": str(self.gdal_cachemax),
            "CHECK_DISK_FREE_SPACE": str(self.check_disk_free_space),
        }


class AppConfig:
    """Core app/web configuration."""

    def __init__(self):
        self.project_name = os.getenv("PROJECT_NAME", "GriidAi")
        self.version = os.getenv("VERSION", "1.0.0")
        self.description = os.getenv("DESCRIPTION", "Geospatial data engineering agent")

        api_v1_str = os.getenv("API_V1_STR", "api/v1")
        self.api_v1_str = "/" + api_v1_str.lstrip("/").rstrip("/")
        self.api_base_url = os.getenv("API_BASE_URL", "http://localhost:8000")
        self.internal_api_base_url = os.getenv("INTERNAL_API_BASE_URL", self.api_base_url)
        self.frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173")
        self.allowed_origins = parse_list_from_env(
            "ALLOWED_ORIGINS", ["http://localhost:5173", "http://localhost:8081", "*"]
        )
        self.rate_limit_default = parse_list_from_env("RATE_LIMIT_DEFAULT", [RATE_LIMIT_DEFAULT])
        self.dev_inline_raster_tiles = os.getenv("DEV_INLINE_RASTER_TILES", "true").lower() in (
            "true",
            "1",
            "t",
            "yes",
        )


class AIConfig:
    """LLM, search, and model-related settings."""

    def __init__(self):
        self.openai_api_key = os.getenv("OPENAI_API_KEY", "")
        self.google_api_key = os.getenv("GOOGLE_API_KEY", "")
        raw_provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
        if raw_provider in ("google", "gemini", "google_genai"):
            raw_provider = "google_genai"
        self.llm_provider = raw_provider
        self.max_tokens = int(os.getenv("MAX_TOKENS", "3000"))
        self.max_llm_call_retries = int(os.getenv("MAX_LLM_CALL_RETRIES", "3"))
        self.tavily_api_key = os.getenv("TAVILY_API_KEY", "")
        self.max_tavily_search_results = int(os.getenv("MAX_TAVILY_SEARCH_RESULTS", "8"))
        self.max_iterations = int(os.getenv("MAX_ITERATIONS", "35"))

        self.enable_llm_guard = os.getenv("ENABLE_LLM_GUARD", "false").lower() in ("true", "1", "t", "yes")
        self.llm_guard_threshold = float(os.getenv("LLM_GUARD_THRESHOLD", "0.7"))
        self.llm_guard_model = os.getenv("LLM_GUARD_MODEL", "ProtectAI/deberta-v3-base-prompt-injection-v2")
        self.llm_guard_match_type = os.getenv("LLM_GUARD_MATCH_TYPE", "FULL")

        self.skip_crs_validation = os.getenv("SKIP_CRS_VALIDATION", "false").lower() == "true"


class AuthConfig:
    """Authentication, OAuth, and internal auth settings."""

    def __init__(self, app: AppConfig):
        self.jwt_secret_key = os.getenv("JWT_SECRET_KEY", "")
        self.jwt_access_token_expire_days = int(os.getenv("JWT_ACCESS_TOKEN_EXPIRE_DAYS", "15"))
        self.jwt_refresh_token_expire_days = int(os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "30"))
        self.jwt_password_reset_token_expire_hours = int(os.getenv("JWT_PASSWORD_RESET_TOKEN_EXPIRE_HOURS", "1"))
        self.auth_max_failed_attempts = int(os.getenv("AUTH_MAX_FAILED_ATTEMPTS", "5"))
        self.auth_lockout_duration_minutes = int(os.getenv("AUTH_LOCKOUT_DURATION_MINUTES", "15"))

        self.tile_service_jwt_secret = os.getenv(
            "TILE_SERVICE_JWT_SECRET", "ISTqzWU_9C4l_oKu1E0YGL0zIwm8E4Ul0WkfqB2lSZ8"
        )
        self.internal_task_update_token = os.getenv("INTERNAL_TASK_UPDATE_TOKEN", "")

        self.google_client_id = os.getenv("GOOGLE_CLIENT_ID", "")
        self.google_client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "")
        self.google_redirect_uri = os.getenv(
            "GOOGLE_REDIRECT_URI", f"{app.api_base_url}{app.api_v1_str}/auth/google/callback"
        )


class DatabaseConfig:
    """Database and checkpoint-related settings."""

    def __init__(self):
        self.postgres_url = os.getenv("POSTGRES_URL", "")
        self.postgres_pool_size = int(os.getenv("POSTGRES_POOL_SIZE", "20"))
        self.postgres_max_overflow = int(os.getenv("POSTGRES_MAX_OVERFLOW", "10"))


class AsyncConfig:
    """Redis, Celery, session tracking, and async runtime settings."""

    def __init__(self):
        self.celery_broker_url = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
        self.celery_result_backend = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")
        self.redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/1")

        self.active_session_ttl_seconds = int(os.getenv("ACTIVE_SESSION_TTL_SECONDS", "3600"))

        self.celery_worker_max_memory_per_child = int(os.getenv("CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB", "512000"))
        self.celery_worker_max_tasks_per_child = int(os.getenv("CELERY_WORKER_MAX_TASKS_PER_CHILD", "20"))
        self.celery_result_expires = int(os.getenv("CELERY_RESULT_EXPIRES", "86400"))
        self.celery_visibility_timeout = int(os.getenv("CELERY_VISIBILITY_TIMEOUT", "14400"))
        self.zombie_task_check_interval = float(os.getenv("ZOMBIE_TASK_CHECK_INTERVAL", "30.0"))
        self.zombie_task_threshold_minutes = float(os.getenv("ZOMBIE_TASK_THRESHOLD_MINUTES", "15.0"))


class StorageConfig:
    """Storage, GCP, and bucket configuration."""

    def __init__(self):
        self.gcp_project_id = os.getenv("GCP_PROJECT_ID", "assetrx-slr")
        self.gcp_region = os.getenv("GCP_REGION", "us-east1")
        self.gcs_bucket = os.getenv("GCS_BUCKET", "griidai-assets")
        self.gcs_signing_service_account_email = os.getenv("GCS_SIGNING_SERVICE_ACCOUNT_EMAIL", "")
        self.gcs_service_account_json = os.getenv("GCS_SERVICE_ACCOUNT_JSON", "")
        self.gcs_key_path = os.getenv("GCS_KEY_PATH", "")
        self.gcs_hmac_access_key = os.getenv("GCS_HMAC_ACCESS_KEY", "")
        self.gcs_hmac_secret_key = os.getenv("GCS_HMAC_SECRET_KEY", "")


class IntegrationsConfig:
    """External service integrations: tiles, email, Langfuse."""

    def __init__(self):
        self.vector_tile_server_url = os.getenv("VECTOR_TILE_SERVER_URL") or "https://dev-vtiles.griidai.com"
        self.raster_tile_server_url = os.getenv("RASTER_TILE_SERVER_URL") or "https://devrtiles.griidai.com"
        self.external_vector_tile_server_key = (
            os.getenv("EXTERNAL_VECTOR_TILE_SERVER_KEY")
            or "9e5691fce3fa4c2692f59f1fe50540b234a00f665885db3f"
        )
        self.external_raster_tile_server_key = (
            os.getenv("EXTERNAL_RASTER_TILE_SERVER_KEY")
            or "lEf6Cj8jJR8C5Nfa4GREKCX9FqTS2FtKyq9Rdf4pnkQ="
        )
        self.tile_auth_mode = os.getenv("TILE_AUTH_MODE", "api_key")

        self.smtp_host = os.getenv("SMTP_HOST", "")
        self.smtp_port = int(os.getenv("SMTP_PORT", "587"))
        self.smtp_user = os.getenv("SMTP_USER", "")
        self.smtp_pass = os.getenv("SMTP_PASS", "")
        self.smtp_from = os.getenv("SMTP_FROM", "noreply@griidai.com")
        self.support_feedback_email = os.getenv("SUPPORT_FEEDBACK_EMAIL", "support@griidai.com")
        self.support_request_email = os.getenv("SUPPORT_REQUEST_EMAIL", "support@griidai.com")

        self.langfuse_secret_key = os.getenv("LANGFUSE_SECRET_KEY", "")
        self.langfuse_public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        self.langfuse_base_url = os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
        self.langfuse_timeout = int(os.getenv("LANGFUSE_TIMEOUT", "120"))


class VectorTileConfig:
    """Vector tile runtime selection and cache behavior."""

    VALID_ENGINES = {"pmtiles"}
    VALID_EMPTY_TILE_MODES = {"empty_mvt", "empty_bytes"}
    VALID_STORAGE_LAYOUTS = {"legacy_runtime", "canonical_partitioned_geoparquet"}

    def __init__(self, environment: Environment):
        self.requested_engine = os.getenv("VECTOR_TILE_ENGINE", "pmtiles").strip().lower()
        # PMTiles is the only vector display engine for this build. DuckDB remains
        # available for table previews and analysis, but not for live vector tiles.
        self.engine = "pmtiles"
        self.duckdb_enabled = False
        self.pmtiles_enabled = True
        self.dual_write = False

        self.duckdb_cache_ttl_seconds = int(os.getenv("VECTOR_TILE_DUCKDB_CACHE_TTL_SECONDS", "3600"))
        self.duckdb_l1_ttl_seconds = int(os.getenv("VECTOR_TILE_DUCKDB_L1_TTL_SECONDS", "10"))
        self.duckdb_lock_timeout_seconds = float(os.getenv("VECTOR_TILE_DUCKDB_LOCK_TIMEOUT_SECONDS", "5.0"))
        self.duckdb_coalesce_wait_seconds = float(os.getenv("VECTOR_TILE_DUCKDB_COALESCE_WAIT_SECONDS", "90.0"))
        self.duckdb_cache_poll_interval_seconds = float(os.getenv("VECTOR_TILE_DUCKDB_CACHE_POLL_INTERVAL_SECONDS", "0.15"))
        self.duckdb_redis_lock_ttl_seconds = int(os.getenv("VECTOR_TILE_DUCKDB_REDIS_LOCK_TTL_SECONDS", "120"))
        self.duckdb_runtime_local_cache_enabled = parse_bool_from_env("VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_ENABLED", True)
        self.duckdb_runtime_local_cache_dir = os.getenv(
            "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_DIR",
            "/tmp/griidai-duckdb-tile-runtime",
        ).strip()
        self.duckdb_runtime_local_cache_wait_seconds = float(
            os.getenv("VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_WAIT_SECONDS", "30.0")
        )
        self.duckdb_runtime_local_cache_download_timeout_seconds = float(
            os.getenv("VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_DOWNLOAD_TIMEOUT_SECONDS", "180.0")
        )
        self.duckdb_runtime_local_cache_resolve_concurrency = int(
            os.getenv("VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_RESOLVE_CONCURRENCY", "4")
        )
        self.duckdb_empty_tile_mode = os.getenv("VECTOR_TILE_DUCKDB_EMPTY_TILE_MODE", "empty_mvt").strip().lower()
        self.cache_schema_version = os.getenv("VECTOR_TILE_CACHE_SCHEMA_VERSION", "v1").strip() or "v1"
        self.storage_layout = os.getenv(
            "VECTOR_TILE_STORAGE_LAYOUT",
            "canonical_partitioned_geoparquet",
        ).strip().lower()
        self.delta_layer_enabled = parse_bool_from_env("VECTOR_DELTA_LAYER_ENABLED", False)
        self.delta_auto_compact_enabled = parse_bool_from_env("VECTOR_DELTA_AUTO_COMPACT_ENABLED", False)
        self.delta_auto_compact_mode = os.getenv("VECTOR_DELTA_AUTO_COMPACT_MODE", "background").strip().lower()
        self.delta_compaction_max_edit_count = int(os.getenv("VECTOR_DELTA_COMPACTION_MAX_EDIT_COUNT", "100"))
        self.delta_compaction_max_sidecar_count = int(os.getenv("VECTOR_DELTA_COMPACTION_MAX_SIDECAR_COUNT", "50"))
        self.delta_compaction_max_edit_ratio = float(os.getenv("VECTOR_DELTA_COMPACTION_MAX_EDIT_RATIO", "0.10"))
        self.delta_compaction_max_bytes = int(os.getenv("VECTOR_DELTA_COMPACTION_MAX_BYTES", "268435456"))
        self.parquet_compression = os.getenv("VECTOR_TILE_PARQUET_COMPRESSION", "zstd").strip().lower()
        self.parquet_compression_level = int(os.getenv("VECTOR_TILE_PARQUET_COMPRESSION_LEVEL", "1"))
        self.parquet_row_group_size = int(os.getenv("VECTOR_TILE_PARQUET_ROW_GROUP_SIZE", "50000"))
        self.partition_split_threshold_bytes = int(os.getenv("VECTOR_TILE_PARTITION_SPLIT_THRESHOLD_BYTES", "524288000"))
        self.partition_max_features_per_file = int(os.getenv("VECTOR_TILE_PARTITION_MAX_FEATURES_PER_FILE", "250000"))
        self.partition_target_bytes = int(os.getenv("VECTOR_TILE_PARTITION_TARGET_BYTES", str(128 * 1024 * 1024)))
        self.single_runtime_max_bytes = int(os.getenv("VECTOR_TILE_SINGLE_RUNTIME_MAX_BYTES", "104857600"))
        self.single_runtime_max_features = int(os.getenv("VECTOR_TILE_SINGLE_RUNTIME_MAX_FEATURES", "500000"))
        self.single_runtime_row_group_size = int(os.getenv("VECTOR_TILE_SINGLE_RUNTIME_ROW_GROUP_SIZE", "10000"))
        self.mvt_extent = int(os.getenv("VECTOR_TILE_MVT_EXTENT", "4096"))
        self.low_zoom_buffer = int(os.getenv("VECTOR_TILE_LOW_ZOOM_BUFFER", "256"))
        self.mid_zoom_buffer = int(os.getenv("VECTOR_TILE_MID_ZOOM_BUFFER", "128"))
        self.high_zoom_buffer = int(os.getenv("VECTOR_TILE_HIGH_ZOOM_BUFFER", "64"))
        self.duckdb_low_zoom_max_attributes = int(
            os.getenv("VECTOR_TILE_DUCKDB_LOW_ZOOM_MAX_ATTRIBUTES", str(VECTOR_TILE_MAX_PROPERTIES))
        )
        self.duckdb_mid_zoom_max_attributes = int(os.getenv("VECTOR_TILE_DUCKDB_MID_ZOOM_MAX_ATTRIBUTES", "16"))
        self.duckdb_high_zoom_max_attributes = int(os.getenv("VECTOR_TILE_DUCKDB_HIGH_ZOOM_MAX_ATTRIBUTES", "32"))
        self.duckdb_l1_max_tile_bytes = int(os.getenv("VECTOR_TILE_DUCKDB_L1_MAX_TILE_BYTES", str(4 * 1024 * 1024)))
        self.duckdb_redis_max_tile_bytes = int(os.getenv("VECTOR_TILE_DUCKDB_REDIS_MAX_TILE_BYTES", str(2 * 1024 * 1024)))
        self.duckdb_prewarm_enabled = parse_bool_from_env("VECTOR_TILE_DUCKDB_PREWARM_ENABLED", True)
        self.duckdb_prewarm_max_tiles = int(os.getenv("VECTOR_TILE_DUCKDB_PREWARM_MAX_TILES", "4"))
        self.duckdb_prewarm_concurrency = int(os.getenv("VECTOR_TILE_DUCKDB_PREWARM_CONCURRENCY", "1"))

        self.validation_errors = self._validate(environment)

        # Compatibility aliases for callers that use the flat settings shim.
        self.vector_tile_engine = self.engine
        self.vector_tile_duckdb_enabled = self.duckdb_enabled
        self.vector_tile_pmtiles_enabled = self.pmtiles_enabled
        self.vector_tile_dual_write = self.dual_write
        self.vector_tile_storage_layout = self.storage_layout
        self.vector_tile_cache_schema_version = self.cache_schema_version
        self.vector_tile_parquet_row_group_size = self.parquet_row_group_size
        self.vector_tile_partition_split_threshold_bytes = self.partition_split_threshold_bytes
        self.vector_tile_partition_max_features_per_file = self.partition_max_features_per_file
        self.vector_tile_partition_target_bytes = self.partition_target_bytes
        self.vector_tile_single_runtime_max_bytes = self.single_runtime_max_bytes
        self.vector_tile_single_runtime_max_features = self.single_runtime_max_features
        self.vector_tile_single_runtime_row_group_size = self.single_runtime_row_group_size

    @property
    def is_valid(self) -> bool:
        return not self.validation_errors

    def _validate(self, environment: Environment) -> list[dict[str, str]]:
        errors: list[dict[str, str]] = []

        if self.engine not in self.VALID_ENGINES:
            errors.append(
                {
                    "code": "CONFIG_INVALID_ENGINE",
                    "message": "VECTOR_TILE_ENGINE must be 'pmtiles'. DuckDB vector tile runtime is disabled.",
                }
            )

        if self.engine == "duckdb" and (not self.duckdb_enabled or (self.pmtiles_enabled and not self.dual_write)):
            errors.append(
                {
                    "code": "CONFIG_ENGINE_CONFLICT",
                    "message": "DuckDB engine requires VECTOR_TILE_DUCKDB_ENABLED=true and PMTiles disabled unless dual-write is enabled.",
                }
            )

        if self.engine == "pmtiles" and (not self.pmtiles_enabled or (self.duckdb_enabled and not self.dual_write)):
            errors.append(
                {
                    "code": "CONFIG_ENGINE_CONFLICT",
                    "message": "PMTiles engine requires VECTOR_TILE_PMTILES_ENABLED=true and DuckDB disabled unless dual-write is enabled.",
                }
            )

        if self.dual_write and environment == Environment.PRODUCTION:
            errors.append(
                {
                    "code": "CONFIG_ENGINE_CONFLICT",
                    "message": "VECTOR_TILE_DUAL_WRITE is not allowed in production.",
                }
            )

        if self.duckdb_empty_tile_mode not in self.VALID_EMPTY_TILE_MODES:
            errors.append(
                {
                    "code": "CONFIG_INVALID_EMPTY_TILE_MODE",
                    "message": "VECTOR_TILE_DUCKDB_EMPTY_TILE_MODE must be 'empty_mvt' or 'empty_bytes'.",
                }
            )

        if self.storage_layout not in self.VALID_STORAGE_LAYOUTS:
            errors.append(
                {
                    "code": "CONFIG_INVALID_STORAGE_LAYOUT",
                    "message": (
                        "VECTOR_TILE_STORAGE_LAYOUT must be either 'legacy_runtime' "
                        "or 'canonical_partitioned_geoparquet'."
                    ),
                }
            )

        if self.delta_compaction_max_edit_ratio <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DELTA_COMPACTION_RATIO",
                    "message": "VECTOR_DELTA_COMPACTION_MAX_EDIT_RATIO must be greater than zero.",
                }
            )

        if self.delta_compaction_max_bytes <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DELTA_COMPACTION_BYTES",
                    "message": "VECTOR_DELTA_COMPACTION_MAX_BYTES must be greater than zero.",
                }
            )

        if self.delta_compaction_max_edit_count <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DELTA_COMPACTION_EDIT_COUNT",
                    "message": "VECTOR_DELTA_COMPACTION_MAX_EDIT_COUNT must be greater than zero.",
                }
            )

        if self.delta_compaction_max_sidecar_count <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DELTA_COMPACTION_SIDECAR_COUNT",
                    "message": "VECTOR_DELTA_COMPACTION_MAX_SIDECAR_COUNT must be greater than zero.",
                }
            )

        if self.delta_auto_compact_mode not in {"background", "inline"}:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DELTA_AUTO_COMPACT_MODE",
                    "message": "VECTOR_DELTA_AUTO_COMPACT_MODE must be 'background' or 'inline'.",
                }
            )

        if self.parquet_row_group_size <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_PARQUET_ROW_GROUP_SIZE",
                    "message": "VECTOR_TILE_PARQUET_ROW_GROUP_SIZE must be greater than zero.",
                }
            )

        if self.partition_split_threshold_bytes <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_PARTITION_SPLIT_THRESHOLD",
                    "message": "VECTOR_TILE_PARTITION_SPLIT_THRESHOLD_BYTES must be greater than zero.",
                }
            )

        if self.partition_max_features_per_file <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_PARTITION_MAX_FEATURES",
                    "message": "VECTOR_TILE_PARTITION_MAX_FEATURES_PER_FILE must be greater than zero.",
                }
            )

        if self.partition_target_bytes <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_PARTITION_TARGET_BYTES",
                    "message": "VECTOR_TILE_PARTITION_TARGET_BYTES must be greater than zero.",
                }
            )

        if self.single_runtime_max_bytes <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_SINGLE_RUNTIME_MAX_BYTES",
                    "message": "VECTOR_TILE_SINGLE_RUNTIME_MAX_BYTES must be greater than zero.",
                }
            )

        if self.single_runtime_max_features <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_SINGLE_RUNTIME_MAX_FEATURES",
                    "message": "VECTOR_TILE_SINGLE_RUNTIME_MAX_FEATURES must be greater than zero.",
                }
            )

        if self.single_runtime_row_group_size <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_SINGLE_RUNTIME_ROW_GROUP_SIZE",
                    "message": "VECTOR_TILE_SINGLE_RUNTIME_ROW_GROUP_SIZE must be greater than zero.",
                }
            )

        if self.duckdb_coalesce_wait_seconds <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_COALESCE_WAIT",
                    "message": "VECTOR_TILE_DUCKDB_COALESCE_WAIT_SECONDS must be greater than zero.",
                }
            )

        if self.duckdb_cache_poll_interval_seconds <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_CACHE_POLL_INTERVAL",
                    "message": "VECTOR_TILE_DUCKDB_CACHE_POLL_INTERVAL_SECONDS must be greater than zero.",
                }
            )

        if self.duckdb_redis_lock_ttl_seconds <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_REDIS_LOCK_TTL",
                    "message": "VECTOR_TILE_DUCKDB_REDIS_LOCK_TTL_SECONDS must be greater than zero.",
                }
            )

        if self.duckdb_runtime_local_cache_wait_seconds <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_RUNTIME_LOCAL_CACHE_WAIT",
                    "message": "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_WAIT_SECONDS must be greater than zero.",
                }
            )

        if self.duckdb_runtime_local_cache_download_timeout_seconds <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_RUNTIME_LOCAL_CACHE_DOWNLOAD_TIMEOUT",
                    "message": "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_DOWNLOAD_TIMEOUT_SECONDS must be greater than zero.",
                }
            )

        if self.duckdb_runtime_local_cache_resolve_concurrency <= 0:
            errors.append(
                {
                    "code": "CONFIG_INVALID_DUCKDB_RUNTIME_LOCAL_CACHE_RESOLVE_CONCURRENCY",
                    "message": "VECTOR_TILE_DUCKDB_RUNTIME_LOCAL_CACHE_RESOLVE_CONCURRENCY must be greater than zero.",
                }
            )

        for env_key, value in (
            ("VECTOR_TILE_DUCKDB_LOW_ZOOM_MAX_ATTRIBUTES", self.duckdb_low_zoom_max_attributes),
            ("VECTOR_TILE_DUCKDB_MID_ZOOM_MAX_ATTRIBUTES", self.duckdb_mid_zoom_max_attributes),
            ("VECTOR_TILE_DUCKDB_HIGH_ZOOM_MAX_ATTRIBUTES", self.duckdb_high_zoom_max_attributes),
            ("VECTOR_TILE_DUCKDB_L1_MAX_TILE_BYTES", self.duckdb_l1_max_tile_bytes),
            ("VECTOR_TILE_DUCKDB_REDIS_MAX_TILE_BYTES", self.duckdb_redis_max_tile_bytes),
            ("VECTOR_TILE_DUCKDB_PREWARM_MAX_TILES", self.duckdb_prewarm_max_tiles),
            ("VECTOR_TILE_DUCKDB_PREWARM_CONCURRENCY", self.duckdb_prewarm_concurrency),
        ):
            if value < 0:
                errors.append(
                    {
                        "code": "CONFIG_INVALID_DUCKDB_ATTRIBUTE_LIMIT",
                        "message": f"{env_key} must be zero or greater.",
                    }
                )

        return errors


class ObservabilityConfig:
    """Logging and metrics configuration."""

    def __init__(self):
        self.log_level = os.getenv("LOG_LEVEL", "INFO")
        self.log_format = os.getenv("LOG_FORMAT", "console")
        self.prometheus_metrics_enabled = os.getenv("PROMETHEUS_METRICS_ENABLED", "false").lower() in (
            "true",
            "1",
            "t",
            "yes",
        )
        self.prometheus_metrics_token = os.getenv("PROMETHEUS_METRICS_TOKEN", "")
        self.prometheus_metrics_allow_localhost = os.getenv(
            "PROMETHEUS_METRICS_ALLOW_LOCALHOST", "false"
        ).lower() in ("true", "1", "t", "yes")
        self.prometheus_metrics_multiproc_dir = os.getenv("PROMETHEUS_METRICS_MULTIPROC_DIR", "")


class Settings:
    """Application settings without using pydantic."""

    def __init__(self):
        self.ENVIRONMENT = get_environment()
        self.execution = ExecutionConfig()
        self.app = AppConfig()
        self.ai = AIConfig()
        self.auth = AuthConfig(self.app)
        self.database = DatabaseConfig()
        self.async_tasks = AsyncConfig()
        self.storage = StorageConfig()
        self.integrations = IntegrationsConfig()
        self.vector_tiles = VectorTileConfig(self.ENVIRONMENT)
        self.observability = ObservabilityConfig()
        self.apply_environment_settings()

    def apply_environment_settings(self):
        env_settings = {
            Environment.DEVELOPMENT: {
                "log_level": "INFO",
                "log_format": "console",
            },
            Environment.PREPRODUCTION: {
                "log_level": "INFO",
                "log_format": "json",
            },
            Environment.PRODUCTION: {
                "log_level": "INFO",
                "log_format": "json",
            },
        }

        current_env_settings = env_settings.get(self.ENVIRONMENT, {})
        if "LOG_LEVEL" not in os.environ:
            self.observability.log_level = current_env_settings["log_level"]
        if "LOG_FORMAT" not in os.environ:
            self.observability.log_format = current_env_settings["log_format"]

    def __getattr__(self, name: str):
        """Temporary compatibility shim while callers move to grouped config sections."""
        sections = (
            self.app,
            self.ai,
            self.auth,
            self.database,
            self.async_tasks,
            self.storage,
            self.integrations,
            self.vector_tiles,
            self.observability,
            self.execution,
        )
        lower_name = name.lower()
        for section in sections:
            if hasattr(section, lower_name):
                return getattr(section, lower_name)
        raise AttributeError(name)

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == Environment.DEVELOPMENT

    @property
    def is_production_like(self) -> bool:
        return self.ENVIRONMENT in (Environment.PREPRODUCTION, Environment.PRODUCTION)


settings = Settings()
