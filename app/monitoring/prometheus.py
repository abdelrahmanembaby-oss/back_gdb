"""Prometheus helpers for the FastAPI application."""

from __future__ import annotations

import ipaddress
import logging
import os
from typing import Optional

from fastapi import Header, HTTPException, Request, status
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client import multiprocess

from app.core.config import settings

logger = logging.getLogger(__name__)


HTTP_REQUESTS_TOTAL = Counter(
    "griidai_http_requests_total",
    "Total number of HTTP requests handled by the API.",
    ["method", "path", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "griidai_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ["method", "path"],
)

HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "griidai_http_requests_in_progress",
    "HTTP requests currently being processed.",
    ["method", "path"],
    multiprocess_mode="livesum",
)


def metrics_enabled() -> bool:
    """Return whether Prometheus exposition is enabled for the API."""
    return settings.observability.prometheus_metrics_enabled


def ensure_metrics_directory() -> None:
    """Create the Prometheus multiprocess directory and export the library env var."""
    multiproc_dir = settings.observability.prometheus_metrics_multiproc_dir
    if metrics_enabled() and multiproc_dir:
        os.makedirs(multiproc_dir, exist_ok=True)
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = multiproc_dir


def resolve_metrics_directory() -> str:
    """Resolve and prepare the multiprocess metrics directory when configured."""
    multiproc_dir = (
        os.getenv("PROMETHEUS_MULTIPROC_DIR")
        or settings.observability.prometheus_metrics_multiproc_dir
        or ""
    ).strip()
    if not multiproc_dir:
        return ""

    try:
        os.makedirs(multiproc_dir, exist_ok=True)
    except OSError:
        logger.exception("failed to create Prometheus multiprocess directory")
        return ""

    if not os.path.isdir(multiproc_dir):
        logger.warning("Prometheus multiprocess path is not a directory: %s", multiproc_dir)
        return ""

    os.environ["PROMETHEUS_MULTIPROC_DIR"] = multiproc_dir
    return multiproc_dir


def should_skip_path(path: str) -> bool:
    """Skip the metrics endpoint itself to avoid self-scrape noise."""
    return path == "/metrics"


def get_metric_path(request: Request) -> str:
    """Use templated route paths when available to control label cardinality."""
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    return route_path or request.url.path


def observe_http_request(method: str, path: str, status_code: int, duration_seconds: float) -> None:
    """Record request counters and latency histograms."""
    HTTP_REQUESTS_TOTAL.labels(method=method, path=path, status=str(status_code)).inc()
    HTTP_REQUEST_DURATION_SECONDS.labels(method=method, path=path).observe(duration_seconds)


def increment_in_progress(method: str, path: str) -> None:
    """Increment the in-progress request gauge."""
    HTTP_REQUESTS_IN_PROGRESS.labels(method=method, path=path).inc()


def decrement_in_progress(method: str, path: str) -> None:
    """Decrement the in-progress request gauge."""
    HTTP_REQUESTS_IN_PROGRESS.labels(method=method, path=path).dec()


def generate_metrics_payload() -> bytes:
    """Generate the current Prometheus exposition payload."""
    multiproc_dir = resolve_metrics_directory()
    if multiproc_dir:
        registry = CollectorRegistry()
        try:
            multiprocess.MultiProcessCollector(registry)
            return generate_latest(registry)
        except ValueError:
            logger.exception("failed to initialize Prometheus multiprocess registry")

    return generate_latest()


def get_metrics_content_type() -> str:
    """Return the Prometheus content type."""
    return CONTENT_TYPE_LATEST


def is_local_metrics_request(request: Request) -> bool:
    """Allow same-instance sidecar scrapes without exposing the endpoint publicly."""
    if not settings.observability.prometheus_metrics_allow_localhost:
        return False

    client = request.client
    if client is None or not client.host:
        return False

    try:
        return ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        return False


def validate_metrics_token(
    request: Request,
    authorization: Optional[str],
    x_prometheus_token: Optional[str],
) -> None:
    """Require the configured bearer token when metrics auth is enabled."""
    if is_local_metrics_request(request):
        return

    expected_token = settings.observability.prometheus_metrics_token
    if not expected_token:
        return

    bearer_value = ""
    if authorization:
        prefix = "bearer "
        if authorization.lower().startswith(prefix):
            bearer_value = authorization[len(prefix):].strip()

    presented_token = bearer_value or (x_prometheus_token or "").strip()
    if presented_token == expected_token:
        return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized metrics request",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def metrics_auth_dependency(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_prometheus_token: Optional[str] = Header(default=None),
) -> None:
    """FastAPI dependency wrapper for metrics token validation."""
    validate_metrics_token(request, authorization, x_prometheus_token)


ensure_metrics_directory()
