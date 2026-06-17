"""Logging configuration and setup for the application.

This module provides structured logging configuration using structlog,
optimized for both local development (pretty console) and GCP Cloud Logging (JSON).
"""

import logging
import sys
from typing import Any, List

import structlog
from app.core.config import Environment, settings


def gcp_metadata_processor(_, __, event_dict: dict) -> dict:
    """Refactor log keys to match Google Cloud Logging (Stackdriver) standards.
    
    1. Maps 'level' -> 'severity'
    2. Maps 'event' -> 'message'
    3. Maps 'trace_id' -> 'logging.googleapis.com/trace'
    """
    # 1. Severity Mapping
    if "level" in event_dict:
        event_dict["severity"] = event_dict.pop("level").upper()

    # 2. Message Mapping (GCP primary display field)
    if "event" in event_dict:
        event_dict["message"] = event_dict.pop("event")

    # 3. Trace Correlation
    if "trace_id" in event_dict and settings.storage.gcp_project_id:
        trace_id = event_dict.pop("trace_id")
        event_dict["logging.googleapis.com/trace"] = f"projects/{settings.storage.gcp_project_id}/traces/{trace_id}"

    return event_dict


def get_structlog_processors(include_file_info: bool = True) -> List[Any]:
    """Get the core structlog processors."""
    processors = [
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
    ]

    if include_file_info:
        processors.append(
            structlog.processors.CallsiteParameterAdder(
                {
                    structlog.processors.CallsiteParameter.FILENAME,
                    structlog.processors.CallsiteParameter.FUNC_NAME,
                    structlog.processors.CallsiteParameter.LINENO,
                    structlog.processors.CallsiteParameter.MODULE,
                }
            )
        )

    # Add environment and identity info
    processors.append(
        lambda _, __, ed: {
            **ed, 
            "environment": settings.ENVIRONMENT.value,
            "service": settings.app.project_name.lower().replace(" ", "-"),
            "version": settings.app.version
        }
    )

    # Add trace_id from context if available
    def add_trace_id(_, __, event_dict):
        from app.core.context import get_trace_id
        tid = get_trace_id()
        if tid:
            event_dict["trace_id"] = tid
        return event_dict

    processors.append(add_trace_id)
    return processors


def setup_logging() -> None:
    """Configure logging for the current environment."""
    is_dev = settings.ENVIRONMENT == Environment.DEVELOPMENT
    
    # 1. Root Level: Use configured level (usually INFO), not hardcoded DEBUG.
    # This keeps third-party libraries (GDAL, rasterio, etc.) silent.
    root_level = getattr(logging, settings.observability.log_level.upper(), logging.INFO)
    
    # 🚀 DEV OVERRIDE: If in development, we want to allow DEBUG logs to pass through
    # the initial filter so we can surgically enable them for 'app'.
    effective_root_level = logging.DEBUG if is_dev else root_level

    # 2. Setup Handlers
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(effective_root_level)
    handlers = [console_handler]

    # 3. Basic Config (for stdlib logging)
    logging.basicConfig(format="%(message)s", level=effective_root_level, handlers=handlers)
    logging.getLogger().setLevel(effective_root_level)
    
    # 4. Application Level: Only 'app' namespace gets DEBUG in development.
    # We explicitly silence third-party libs by setting them back to the original root_level.
    app_level = logging.DEBUG if is_dev else root_level
    logging.getLogger("app").setLevel(app_level)

    # Surgically silence noisy libs in all environments.
    noisy_libs = [
        "rasterio", "fiona", "botocore", "httpx", "urllib3",
        "openai", "httpcore", "langchain", "langgraph", "asyncpg",
    ]
    for logger_name in noisy_libs:
        logging.getLogger(logger_name).setLevel(logging.WARNING)

    # 3. Structlog Config
    shared_processors = get_structlog_processors(include_file_info=is_dev)

    if settings.observability.log_format == "console":
        structlog.configure(
            processors=[*shared_processors, structlog.dev.ConsoleRenderer()],
            wrapper_class=structlog.stdlib.BoundLogger,
            logger_factory=structlog.stdlib.LoggerFactory(),
            cache_logger_on_first_use=True,
        )
    else:
        # GCP-Native JSON Logging
        structlog.configure(
            processors=[
                *shared_processors,
                gcp_metadata_processor, # Map keys for GCP
                structlog.processors.JSONRenderer(),
            ],
            wrapper_class=structlog.stdlib.BoundLogger,
            logger_factory=structlog.stdlib.LoggerFactory(),
            cache_logger_on_first_use=True,
        )


# Initialize logging
setup_logging()
logger = structlog.get_logger("app")

# Log startup status
logger.info(
    "logging_initialized",
    environment=settings.ENVIRONMENT.value,
    log_level=settings.observability.log_level,
    log_format=settings.observability.log_format,
    gcp_project=settings.storage.gcp_project_id
)
