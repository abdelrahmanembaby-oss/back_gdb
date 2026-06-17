"""Tiny in-memory TTL cache for asset metadata."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any

_ASSET_METADATA_PREFIX = "asset-metadata"
_ASSET_METADATA_TTL_SECONDS = 3600
_ASSET_METADATA_MAX_ENTRIES = 256

_asset_metadata_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()


def build_asset_metadata_cache_key(
    asset_id: str,
    layer: str | None,
    updated_at_iso: str,
    gcs_uri: str,
    read_func: str,
    skip_bounds: bool = False,
) -> str:
    payload = {
        "layer": layer,
        "updated_at_iso": updated_at_iso,
        "gcs_uri": gcs_uri,
        "read_func": read_func,
        "skip_bounds": skip_bounds,
    }
    fingerprint = hashlib.md5(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return f"{_ASSET_METADATA_PREFIX}:{asset_id}:{fingerprint}"


def _purge_expired(now: float) -> None:
    expired_keys = [
        key for key, (expires_at, _) in _asset_metadata_cache.items()
        if expires_at <= now
    ]
    for key in expired_keys:
        _asset_metadata_cache.pop(key, None)


async def get_asset_metadata_cache(key: str) -> dict[str, Any] | None:
    now = time.time()
    entry = _asset_metadata_cache.get(key)
    if entry is None:
        return None

    expires_at, value = entry
    if expires_at <= now:
        _asset_metadata_cache.pop(key, None)
        return None

    _asset_metadata_cache.move_to_end(key)
    return value


async def set_asset_metadata_cache(
    key: str,
    value: dict[str, Any],
    ttl: int = _ASSET_METADATA_TTL_SECONDS,
) -> None:
    now = time.time()
    _purge_expired(now)

    _asset_metadata_cache[key] = (now + ttl, value)
    _asset_metadata_cache.move_to_end(key)

    while len(_asset_metadata_cache) > _ASSET_METADATA_MAX_ENTRIES:
        _asset_metadata_cache.popitem(last=False)


async def invalidate_asset_metadata(asset_id: str) -> int:
    prefix = f"{_ASSET_METADATA_PREFIX}:{asset_id}:"
    matching_keys = [key for key in list(_asset_metadata_cache.keys()) if key.startswith(prefix)]
    for key in matching_keys:
        _asset_metadata_cache.pop(key, None)
    return len(matching_keys)
