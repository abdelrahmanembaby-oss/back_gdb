from __future__ import annotations

import logging
import os
import time

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse

from shared_gateway.auth import APIKeyValidator, AuthBackendUnavailableError, as_bool
from shared_gateway.http import (
    apply_tile_cors_headers,
    filter_query_items,
    filter_request_headers,
    filter_response_headers,
)
from shared_gateway.id_tokens import IDTokenProvider
from shared_gateway.origins import parse_allowed_origins, parse_allowed_referer_hosts, resolve_request_origin

logger = logging.getLogger("vectortiles-gateway")
logging.basicConfig(level=logging.INFO)


class Settings:
    def __init__(self) -> None:
        self.origin_base_url = os.getenv("ORIGIN_BASE_URL", "").rstrip("/")
        self.origin_require_id_token = as_bool(
            os.getenv("ORIGIN_REQUIRE_ID_TOKEN"),
            default=True,
        )
        self.origin_audience = os.getenv("ORIGIN_AUDIENCE", self.origin_base_url)
        self.origin_timeout_seconds = float(os.getenv("ORIGIN_TIMEOUT_SECONDS", "30"))
        self.api_key_header = os.getenv("API_KEY_HEADER", "x-api-key")
        self.allow_api_key_query = as_bool(os.getenv("ALLOW_API_KEY_QUERY"), default=True)
        self.use_redis_keys = as_bool(os.getenv("USE_REDIS_KEYS"), default=False)
        self.redis_url = os.getenv("REDIS_URL", "").strip() or None
        self.redis_host = os.getenv("REDIS_HOST", "").strip() or None
        self.redis_port = int(os.getenv("REDIS_PORT", "6379"))
        self.redis_db = int(os.getenv("REDIS_DB", "0"))
        self.redis_auth_string = os.getenv("REDIS_AUTH_STRING", "").strip() or None
        self.redis_key_prefix = os.getenv("REDIS_KEY_PREFIX", "active-session:")
        self.redis_lookup_timeout_seconds = float(
            os.getenv("REDIS_LOOKUP_TIMEOUT_SECONDS", "2")
        )
        self.allowed_origins = parse_allowed_origins(os.getenv("ALLOWED_ORIGINS"))
        self.allowed_referer_hosts = parse_allowed_referer_hosts(
            os.getenv("ALLOWED_REFERER_HOSTS")
        )
        self.allow_headers = os.getenv(
            "CORS_ALLOW_HEADERS",
            "Authorization,Content-Type,Range,If-Match,X-API-Key",
        )
        self.enable_request_log = as_bool(os.getenv("ENABLE_REQUEST_LOG"), default=True)
        self.api_keys_csv = os.getenv("API_KEYS_CSV", "")


settings = Settings()

if not settings.origin_base_url:
    raise RuntimeError("ORIGIN_BASE_URL is required")
if not settings.allowed_origins:
    raise RuntimeError("ALLOWED_ORIGINS must contain at least one allowed origin")

app = FastAPI(title="vectortiles-gateway", version="2.0.0")


@app.on_event("startup")
async def startup() -> None:
    timeout = httpx.Timeout(settings.origin_timeout_seconds)
    app.state.http_client = httpx.AsyncClient(timeout=timeout)
    app.state.api_key_validator = APIKeyValidator.from_settings(
        api_keys_csv=settings.api_keys_csv,
        use_redis_keys=settings.use_redis_keys,
        redis_url=settings.redis_url,
        redis_host=settings.redis_host,
        redis_port=settings.redis_port,
        redis_db=settings.redis_db,
        redis_auth_string=settings.redis_auth_string,
        redis_key_prefix=settings.redis_key_prefix,
        redis_lookup_timeout_seconds=settings.redis_lookup_timeout_seconds,
    )
    await app.state.api_key_validator.startup()
    app.state.origin_token_provider = (
        IDTokenProvider(settings.origin_audience)
        if settings.origin_require_id_token
        else None
    )
    logger.info(
        "vector gateway started (redis_keys=%s origin=%s)",
        settings.use_redis_keys,
        settings.origin_base_url,
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    await app.state.http_client.aclose()
    await app.state.api_key_validator.shutdown()


def _extract_api_key(request: Request) -> str | None:
    header_value = request.headers.get(settings.api_key_header)
    if header_value:
        return header_value.strip()
    if settings.allow_api_key_query:
        query_value = request.query_params.get("api_key")
        return query_value.strip() if query_value else None
    return None


def _resolve_allowed_origin(request: Request) -> str | None:
    return resolve_request_origin(
        origin_header=request.headers.get("origin"),
        referer_header=request.headers.get("referer"),
        allowed_origins=settings.allowed_origins,
        allowed_referer_hosts=settings.allowed_referer_hosts,
    )


def _cors_headers(origin: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    apply_tile_cors_headers(
        headers,
        origin=origin,
        allow_headers=settings.allow_headers,
        expose_headers="Content-Length,Content-Range,ETag,Accept-Ranges",
    )
    return headers


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.options("/{full_path:path}")
async def preflight(request: Request, full_path: str) -> Response:
    del full_path
    origin = _resolve_allowed_origin(request)
    if not origin:
        return PlainTextResponse("forbidden origin", status_code=403)
    return Response(status_code=204, headers=_cors_headers(origin))


@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
async def proxy(request: Request, full_path: str) -> Response:
    started = time.perf_counter()
    origin = _resolve_allowed_origin(request)
    if not origin:
        return PlainTextResponse("forbidden origin", status_code=403)

    api_key = _extract_api_key(request)
    try:
        is_valid = await app.state.api_key_validator.validate(api_key)
    except AuthBackendUnavailableError:
        logger.exception("authorization backend unavailable")
        return PlainTextResponse("authorization backend unavailable", status_code=503)

    if not is_valid:
        return PlainTextResponse("unauthorized", status_code=401)

    origin_url = f"{settings.origin_base_url}/{full_path}"
    passthrough_query = filter_query_items(
        request.query_params.multi_items(),
        {"api_key", "token", "jwt"},
    )
    forward_headers = filter_request_headers(
        request.headers.items(),
        {"authorization", "x-api-key", "origin", "referer"},
    )

    if settings.origin_require_id_token:
        token = await app.state.origin_token_provider.get()
        forward_headers["Authorization"] = f"Bearer {token}"

    request_body = b"" if request.method == "HEAD" else await request.body()
    upstream_request = app.state.http_client.build_request(
        method=request.method,
        url=origin_url,
        params=passthrough_query,
        headers=forward_headers,
        content=request_body,
    )

    try:
        upstream = await app.state.http_client.send(
            upstream_request,
            stream=True,
        )
    except httpx.HTTPError:
        logger.exception("proxy error: method=%s path=%s", request.method, request.url.path)
        return PlainTextResponse("upstream request failed", status_code=502)

    try:
        content = (
            b""
            if request.method == "HEAD"
            else b"".join([chunk async for chunk in upstream.aiter_raw()])
        )

        response_headers = filter_response_headers(upstream.headers.items())
        apply_tile_cors_headers(
            response_headers,
            origin=origin,
            allow_headers=settings.allow_headers,
            expose_headers="Content-Length,Content-Range,ETag,Accept-Ranges",
        )
        response_headers["X-Content-Type-Options"] = "nosniff"
        response_headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        if settings.enable_request_log:
            duration_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "request ok: method=%s path=%s status=%s duration_ms=%d content_type=%s "
                "content_encoding=%s bytes=%d",
                request.method,
                request.url.path,
                upstream.status_code,
                duration_ms,
                upstream.headers.get("content-type", ""),
                upstream.headers.get("content-encoding", ""),
                len(content),
            )

        return Response(
            content=content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=response_headers,
        )
    finally:
        await upstream.aclose()
