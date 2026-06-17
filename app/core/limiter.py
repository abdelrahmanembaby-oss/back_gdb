"""Rate limiting configuration for the application.

This module configures rate limiting using SlowAPI backed by Redis so
limits are shared across workers. Authenticated requests are rate-limited
by user ID when available, with client IP as the fallback key.
"""

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.core.config import settings
from app.core.rate_limits import RATE_LIMIT_AUTH_DEFAULT, RATE_LIMIT_CHAT_DEFAULT, RATE_LIMIT_DEFAULT
from app.utils.auth import verify_token


def _rate_limit_key(request: Request) -> str:
    """Prefer authenticated user ID for rate limiting, else fall back to IP."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            try:
                user_id, _session_id = verify_token(token)
            except ValueError:
                user_id = None
            if user_id:
                return f"user:{user_id}"

    client_ip = get_remote_address(request)
    return f"ip:{client_ip}"


def _read_limit_value(raw: object, fallback: str) -> str:
    """Normalize limit config from admin settings or env-backed defaults."""
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list):
        first = next((item for item in raw if isinstance(item, str) and item.strip()), None)
        if first:
            return first.strip()
    return fallback

# Initialize rate limiter
limiter = Limiter(
    key_func=_rate_limit_key,
    default_limits=[RATE_LIMIT_DEFAULT],
    storage_uri=settings.async_tasks.redis_url,
    in_memory_fallback_enabled=True,
)

def get_dynamic_chat_limit() -> str:
    """Fetch the chat rate limit from system config."""
    from app.services.config_service import config_service
    return _read_limit_value(config_service.get("rate_limit.chat", [RATE_LIMIT_CHAT_DEFAULT]), RATE_LIMIT_CHAT_DEFAULT)


def get_dynamic_auth_limit() -> str:
    """Fetch the auth rate limit from system config."""
    from app.services.config_service import config_service
    return _read_limit_value(config_service.get("rate_limit.auth", [RATE_LIMIT_AUTH_DEFAULT]), RATE_LIMIT_AUTH_DEFAULT)


def get_dynamic_default_limit() -> str:
    """Fetch the default rate limit from system config."""
    from app.services.config_service import config_service
    return _read_limit_value(config_service.get("rate_limit.default", [RATE_LIMIT_DEFAULT]), RATE_LIMIT_DEFAULT)
