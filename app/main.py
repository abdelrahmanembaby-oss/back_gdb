"""This file contains the main application entry point."""

from contextlib import asynccontextmanager
import os
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
)

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from app.core.middleware import SelectiveGZipMiddleware, TraceMiddleware
from app.api.v1.api import api_router
from app.core.config import settings
from app.core.limiter import limiter
from app.core.logging import logger
from app.services.database import database_service
from app.core.redis import close_redis_clients
from app.services.pg_pool import close_async_pg_pool
from app.monitoring.prometheus import (
    generate_metrics_payload,
    get_metrics_content_type,
    metrics_auth_dependency,
    metrics_enabled,
)

# Load environment variables
load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle application startup and shutdown events."""
    logger.info(
        "application_startup",
        project_name=settings.app.project_name,
        version=settings.app.version,
        api_prefix=settings.app.api_v1_str,
    )

    # Configure GCS auth (ADC first; optional Secret Manager JSON env)
    from app.services.storage.gcs_auth import configure_gcs_auth

    configure_gcs_auth()

    # Initialize execution backends (Celery, etc.)
    from app.core.tool_registry import initialize_executors

    initialize_executors()

    # Warm config cache so sync consumers (e.g. SlowAPI limit callbacks)
    # can read admin-configured values without blocking on DB access.
    from app.services.config_service import config_service

    await config_service.warm_cache()

    # Expand anyio thread pool for blocking I/O offload (run_in_threadpool / asyncio.to_thread).
    # Formula: cpu_count × 8, clamped to [40, 200]. Env var THREAD_POOL_SIZE overrides.
    from anyio.lowlevel import RunVar
    from anyio import CapacityLimiter

    try:
        cpu_count = os.cpu_count() or 2
        default_limit = min(200, max(40, cpu_count * 8))
        limit = int(os.environ.get("THREAD_POOL_SIZE", default_limit))
        RunVar("_default_thread_limiter").set(CapacityLimiter(limit))
        logger.info("thread_pool_configured", limit=limit, cpu_count=cpu_count)
    except Exception as e:
        logger.warning(f"Failed to expand thread pool: {e}")

    vector_tile_status: dict[str, Any] = {
        "engine": settings.vector_tiles.engine,
        "config_valid": settings.vector_tiles.is_valid,
        "status": "healthy" if settings.vector_tiles.is_valid else "unhealthy",
        "errors": settings.vector_tiles.validation_errors,
    }
    logger.info(
        "vector_tile_engine_configured",
        engine=settings.vector_tiles.engine,
        pmtiles_enabled=settings.vector_tiles.pmtiles_enabled,
        duckdb_enabled=settings.vector_tiles.duckdb_enabled,
        dual_write=settings.vector_tiles.dual_write,
    )
    if settings.vector_tiles.validation_errors:
        logger.error(
            "vector_tile_config_invalid",
            engine=settings.vector_tiles.engine,
            errors=settings.vector_tiles.validation_errors,
        )
    elif settings.vector_tiles.engine == "duckdb":
        from app.services.duckdb_service import duckdb_service

        duckdb_tile_check = duckdb_service.check_vector_tile_capabilities()
        vector_tile_status.update(
            {
                "status": "healthy" if duckdb_tile_check.get("ok") else "unhealthy",
                "duckdb_capabilities": duckdb_tile_check,
            }
        )
        if duckdb_tile_check.get("ok"):
            logger.info("vector_tile_duckdb_self_test_ok", details=duckdb_tile_check)
        else:
            logger.error("vector_tile_duckdb_self_test_failed", details=duckdb_tile_check)
    else:
        logger.info("vector_tile_engine_configured", engine=settings.vector_tiles.engine)
    app.state.vector_tile_runtime_status = vector_tile_status

    yield

    # Cleanup on shutdown
    logger.info("application_shutdown")
    try:
        tool_generation_agent = getattr(app.state, "tool_generation_agent", None)
        if tool_generation_agent:
            await tool_generation_agent.aclose()

        # Close Redis connections
        await close_redis_clients()

        # Close database engine connections
        await database_service.dispose()
        await close_async_pg_pool()
        logger.info("database_connections_closed")
    except Exception as e:
        logger.error(f"error_during_shutdown_cleanup: {str(e)}")


app = FastAPI(
    title=settings.app.project_name,
    version=settings.app.version,
    description=settings.app.description,
    openapi_url="/openapi.json",
    lifespan=lifespan,
)


# Add custom tracing middleware first
app.add_middleware(TraceMiddleware)

# Set up rate limiter exception handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Handle validation errors from request data as a single string."""
    # Log as before
    logger.error(
        "validation_error",
        client_host=request.client.host if request.client else "unknown",
        path=request.url.path,
        errors=str(exc.errors()),
    )

    # Just return the first error message as string
    first_error_msg = exc.errors()[0]["msg"] if exc.errors() else "Invalid request"
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": first_error_msg},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error(
        "unhandled_exception",
        path=request.url.path,
        method=request.method,
        error=str(exc),
        exc_info=True,
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error"},
    )


# Set up CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.app.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=3600,
)

# Gzip responses except for streaming/binary endpoints.
app.add_middleware(
    SelectiveGZipMiddleware,
    minimum_size=500,
    exclude_paths=(
        f"{settings.app.api_v1_str}/session/sse",
        f"{settings.app.api_v1_str}/files/download",
        f"{settings.app.api_v1_str}/tiles",
    ),
)

# Include API router
app.include_router(api_router, prefix=settings.app.api_v1_str)


@app.get("/")
def root(request: Request):
    """Root endpoint returning basic API information."""
    logger.info("root_endpoint_called")
    return {
        "name": settings.app.project_name,
        "version": settings.app.version,
        "status": "healthy",
        "environment": settings.ENVIRONMENT.value,
        "swagger_url": "/docs",
        "openapi_url": "/openapi.json",
        "redoc_url": "/redoc",
    }


@app.get("/health")
async def health_check(request: Request) -> Dict[str, Any]:
    """Health check endpoint with environment-specific information.

    Returns:
        Dict[str, Any]: Health status information
    """
    logger.info("health_check_called")

    # Check database connectivity
    db_healthy = await database_service.health_check()
    vector_tile_status = getattr(
        request.app.state,
        "vector_tile_runtime_status",
        {
            "engine": settings.vector_tiles.engine,
            "config_valid": settings.vector_tiles.is_valid,
            "status": "healthy" if settings.vector_tiles.is_valid else "unhealthy",
            "errors": settings.vector_tiles.validation_errors,
        },
    )
    vector_tiles_healthy = vector_tile_status.get("status") == "healthy"

    response = {
        "status": "healthy" if db_healthy and vector_tiles_healthy else "degraded",
        "version": settings.app.version,
        "environment": settings.ENVIRONMENT.value,
        "components": {
            "api": "healthy",
            "database": "healthy" if db_healthy else "unhealthy",
            "vector_tiles": "healthy" if vector_tiles_healthy else "unhealthy",
        },
        "vector_tiles": vector_tile_status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    # If DB is unhealthy, set the appropriate status code
    status_code = status.HTTP_200_OK if db_healthy and vector_tiles_healthy else status.HTTP_503_SERVICE_UNAVAILABLE

    return JSONResponse(content=response, status_code=status_code)


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(_: None = Depends(metrics_auth_dependency)) -> Response:
    """Expose Prometheus metrics for the preprod monitoring stack."""
    if not metrics_enabled():
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    return Response(
        content=generate_metrics_payload(),
        media_type=get_metrics_content_type(),
    )
