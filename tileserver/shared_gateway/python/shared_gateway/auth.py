from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import quote

import redis.asyncio as redis
from redis.asyncio import Redis
from redis.exceptions import RedisError


class AuthBackendUnavailableError(RuntimeError):
    """Raised when the configured auth backend cannot be reached."""


def as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def split_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def build_redis_url(
    *,
    redis_url: str | None,
    redis_host: str | None,
    redis_port: int,
    redis_db: int,
    redis_auth_string: str | None,
) -> str:
    if redis_url and redis_url.strip():
        return redis_url.strip()
    if not redis_host:
        raise ValueError("REDIS_HOST is required when REDIS_URL is not set")

    auth_segment = ""
    if redis_auth_string:
        auth_segment = f":{quote(redis_auth_string, safe='')}@"

    return f"redis://{auth_segment}{redis_host}:{redis_port}/{redis_db}"


@dataclass(slots=True)
class APIKeyValidator:
    static_api_keys: tuple[str, ...]
    use_redis_keys: bool
    redis_key_prefix: str
    redis_lookup_timeout_seconds: float
    redis_url: str | None = None
    _redis_client: Redis | None = None

    @classmethod
    def from_settings(
        cls,
        *,
        api_keys_csv: str | None,
        use_redis_keys: bool,
        redis_url: str | None,
        redis_host: str | None,
        redis_port: int,
        redis_db: int,
        redis_auth_string: str | None,
        redis_key_prefix: str,
        redis_lookup_timeout_seconds: float,
    ) -> "APIKeyValidator":
        static_api_keys = split_csv(api_keys_csv)
        resolved_redis_url: str | None = None

        if use_redis_keys:
            resolved_redis_url = build_redis_url(
                redis_url=redis_url,
                redis_host=redis_host,
                redis_port=redis_port,
                redis_db=redis_db,
                redis_auth_string=redis_auth_string,
            )
        elif not static_api_keys:
            raise ValueError(
                "API_KEYS_CSV must contain at least one key when USE_REDIS_KEYS=false"
            )

        return cls(
            static_api_keys=static_api_keys,
            use_redis_keys=use_redis_keys,
            redis_url=resolved_redis_url,
            redis_key_prefix=redis_key_prefix,
            redis_lookup_timeout_seconds=redis_lookup_timeout_seconds,
        )

    async def startup(self) -> None:
        if not self.use_redis_keys or self.redis_url is None or self._redis_client is not None:
            return

        self._redis_client = redis.from_url(
            self.redis_url,
            socket_timeout=self.redis_lookup_timeout_seconds,
            socket_connect_timeout=self.redis_lookup_timeout_seconds,
            health_check_interval=30,
            retry_on_timeout=False,
        )

    async def shutdown(self) -> None:
        if self._redis_client is None:
            return
        await self._redis_client.aclose()
        self._redis_client = None

    async def validate(self, candidate: str | None) -> bool:
        if not candidate:
            return False

        if self.use_redis_keys:
            if self._redis_client is None:
                await self.startup()
            assert self._redis_client is not None
            lookup_key = f"{self.redis_key_prefix}{candidate}"
            try:
                return bool(await self._redis_client.exists(lookup_key))
            except RedisError as exc:
                raise AuthBackendUnavailableError("Redis lookup failed") from exc

        return any(
            hmac.compare_digest(candidate, expected) for expected in self.static_api_keys
        )

    async def ping(self) -> bool:
        if not self.use_redis_keys:
            return True
        if self._redis_client is None:
            await self.startup()
        assert self._redis_client is not None
        try:
            return bool(await self._redis_client.ping())
        except RedisError as exc:
            raise AuthBackendUnavailableError("Redis ping failed") from exc

