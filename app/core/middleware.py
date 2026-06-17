"""Middleware for tracking and propagating trace IDs across requests, metrics, and other cross-cutting concerns."""

import time
from typing import Callable, Iterable, Optional

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response as StarletteResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# 1×1 transparent PNG — returned for raster tile requests outside the image bounds.
_EMPTY_TILE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

from app.core.context import generate_trace_id, reset_trace_id, set_trace_id
from app.core.logging import logger
from app.monitoring.prometheus import (
    decrement_in_progress,
    increment_in_progress,
    metrics_enabled,
    observe_http_request,
    should_skip_path,
)


class TraceMiddleware(BaseHTTPMiddleware):
    """Middleware that handles X-Trace-ID for every request.

    It reads from incoming headers or generates a new one, sets it in
    the context for logging, and returns it in the response header.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # 1. Get or generate trace ID
        trace_id = request.headers.get("X-Trace-ID") or generate_trace_id()
        metric_path = request.url.path
        should_record_metrics = metrics_enabled() and not should_skip_path(metric_path)

        # 2. Set in context for logging
        trace_token = set_trace_id(trace_id)

        start_time = time.time()
        if should_record_metrics:
            increment_in_progress(request.method, metric_path)

        # 3. Log request start (trace_id will be auto-added by structlog)
        logger.info(
            "http_request_start",
            method=request.method,
            path=request.url.path,
            client_ip=request.client.host if request.client else "unknown",
        )

        response: Response
        status_code = 500

        try:
            try:
                response = await call_next(request)
                status_code = response.status_code
            except Exception as e:
                # Handle TileOutsideBounds gracefully — return an empty transparent PNG
                # instead of a noisy 500 for every map tile outside the raster extent.
                from rio_tiler.errors import TileOutsideBounds
                if isinstance(e, TileOutsideBounds):
                    response = StarletteResponse(
                        content=_EMPTY_TILE_PNG,
                        status_code=204,
                        media_type="image/png",
                    )
                    status_code = 204
                else:
                    logger.error(
                        "http_request_error",
                        error=str(e),
                        duration=time.time() - start_time,
                        exc_info=True
                    )
                    # Return JSON error with trace_id so the UI can show a reference ID to the user.
                    from fastapi.responses import JSONResponse
                    response = JSONResponse(
                        status_code=500,
                        content={
                            "detail": "Internal Server Error",
                            "trace_id": trace_id,
                            "message": "An unexpected error occurred. Please provide the trace_id when reporting this issue."
                        },
                    )

            process_time = time.time() - start_time
            response.headers["X-Trace-ID"] = trace_id
            response.headers["X-Process-Time"] = str(process_time)

            logger.info(
                "http_request_end",
                status_code=status_code,
                duration=process_time,
            )

            if should_record_metrics:
                observe_http_request(request.method, metric_path, status_code, process_time)
                decrement_in_progress(request.method, metric_path)

            return response
        finally:
            reset_trace_id(trace_token)


class SelectiveGZipMiddleware:
    """Apply gzip compression except for explicitly excluded paths."""

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int = 500,
        exclude_paths: Optional[Iterable[str]] = None,
    ) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)
        self.exclude_paths = tuple(exclude_paths or ())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if self.exclude_paths and any(path.startswith(prefix) for prefix in self.exclude_paths):
            await self.app(scope, receive, send)
            return

        await self.gzip(scope, receive, send)
