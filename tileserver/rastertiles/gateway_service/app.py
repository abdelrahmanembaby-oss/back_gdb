from __future__ import annotations

import os
import time
import uuid

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from shared_gateway.auth import APIKeyValidator, AuthBackendUnavailableError, as_bool
from shared_gateway.http import (
    filter_query_items,
    filter_request_headers,
    filter_response_headers,
)
from shared_gateway.id_tokens import IDTokenProvider
from shared_gateway.origins import (
    parse_allowed_origins,
    parse_allowed_referer_hosts,
    resolve_request_origin,
)


class Settings:
    def __init__(self) -> None:
        self.api_keys_csv = os.getenv("API_KEYS_CSV", "")
        self.origin_base_url = os.getenv("ORIGIN_BASE_URL", "").rstrip("/")
        self.origin_timeout_seconds = float(os.getenv("ORIGIN_TIMEOUT_SECONDS", "30"))
        self.api_key_header = os.getenv("API_KEY_HEADER", "x-api-key")
        self.allow_api_key_query = as_bool(os.getenv("ALLOW_API_KEY_QUERY"), default=True)
        self.origin_require_id_token = as_bool(
            os.getenv("ORIGIN_REQUIRE_ID_TOKEN"),
            default=True,
        )
        self.origin_audience = os.getenv("ORIGIN_AUDIENCE", self.origin_base_url)
        self.debug_perf = as_bool(os.getenv("DEBUG_PERF_ENABLED"), default=False)
        self.cors_allowed_origins = parse_allowed_origins(
            os.getenv("CORS_ALLOWED_ORIGINS", "https://dev.main.com,http://localhost:5173")
        )
        self.allowed_referer_hosts = parse_allowed_referer_hosts(
            os.getenv("ALLOWED_REFERER_HOSTS")
        )
        self.enforce_web_origin = as_bool(
            os.getenv("ENFORCE_WEB_ORIGIN"),
            default=False,
        )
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


settings = Settings()

if not settings.origin_base_url:
    raise RuntimeError(
        "ORIGIN_BASE_URL is required. Provide private origin Cloud Run URL via Secret Manager."
    )


app = FastAPI(title="rtiles-gateway", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_allowed_origins),
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*", "x-api-key"],
    expose_headers=[
        "cache-control",
        "content-type",
        "etag",
        "last-modified",
        "x-request-id",
        "x-debug-gateway-latency-ms",
        "x-debug-origin-latency-ms",
        "x-debug-cog-uri",
    ],
)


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


def _request_origin_allowed(request: Request) -> bool:
    return (
        resolve_request_origin(
            origin_header=request.headers.get("origin"),
            referer_header=request.headers.get("referer"),
            allowed_origins=settings.cors_allowed_origins,
            allowed_referer_hosts=settings.allowed_referer_hosts,
        )
        is not None
    )


def _proxy_response_headers(upstream: httpx.Response) -> dict[str, str]:
    return filter_response_headers(
        upstream.headers.items(),
        passthrough={
            "cache-control",
            "content-type",
            "etag",
            "last-modified",
            "content-length",
            "expires",
        },
        include_debug_headers=settings.debug_perf,
    )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "gateway"}


@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
async def proxy_catch_all(request: Request, full_path: str) -> Response:
    if settings.enforce_web_origin and not _request_origin_allowed(request):
        raise HTTPException(
            status_code=403,
            detail="Request origin is not allowed for this tile service.",
        )

    key = _extract_api_key(request=request)
    try:
        is_valid = await app.state.api_key_validator.validate(key)
    except AuthBackendUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    if not is_valid:
        raise HTTPException(status_code=401, detail="Invalid API key")

    started = time.perf_counter()
    request_id = uuid.uuid4().hex[:12]
    origin_url = f"{settings.origin_base_url}/{full_path}"

    passthrough_query = filter_query_items(
        request.query_params.multi_items(),
        {"api_key", "token"},
    )

    forward_headers = filter_request_headers(
        request.headers.items(),
        {"authorization", "x-api-key", "origin", "referer"},
    )
    forward_headers["Accept"] = request.headers.get("accept", "*/*")
    forward_headers["User-Agent"] = request.headers.get("user-agent", "rtiles-gateway")
    forward_headers["X-Request-Id"] = request_id

    for header_name in ("if-none-match", "if-modified-since"):
        header_value = request.headers.get(header_name)
        if header_value:
            forward_headers[header_name] = header_value

    if settings.origin_require_id_token:
        token = await app.state.origin_token_provider.get()
        forward_headers["Authorization"] = f"Bearer {token}"

    try:
        upstream = await app.state.http_client.request(
            method=request.method,
            url=origin_url,
            params=passthrough_query,
            headers=forward_headers,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Origin request failed: {exc}")

    headers = _proxy_response_headers(upstream)
    headers["X-Request-Id"] = request_id

    if settings.debug_perf:
        latency_ms = (time.perf_counter() - started) * 1000
        headers["X-Debug-Gateway-Latency-Ms"] = f"{latency_ms:.2f}"

    content = upstream.content if request.method.upper() != "HEAD" else b""
    return Response(
        content=content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
        headers=headers,
    )
