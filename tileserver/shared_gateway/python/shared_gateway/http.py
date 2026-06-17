from __future__ import annotations

from typing import Iterable


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
}


def filter_query_items(
    items: Iterable[tuple[str, str]],
    excluded_keys: set[str],
) -> list[tuple[str, str]]:
    return [(key, value) for key, value in items if key.lower() not in excluded_keys]


def filter_request_headers(
    headers: Iterable[tuple[str, str]],
    excluded_headers: set[str],
) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for key, value in headers:
        lowered = key.lower()
        if lowered in HOP_BY_HOP_HEADERS or lowered in excluded_headers:
            continue
        filtered[key] = value
    return filtered


def filter_response_headers(
    headers: Iterable[tuple[str, str]],
    *,
    passthrough: set[str] | None = None,
    include_debug_headers: bool = False,
) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for key, value in headers:
        lowered = key.lower()
        if lowered in HOP_BY_HOP_HEADERS:
            continue
        if passthrough is None or lowered in passthrough:
            filtered[key] = value
            continue
        if include_debug_headers and lowered.startswith("x-debug-"):
            filtered[key] = value
    return filtered


def append_vary_header(headers: dict[str, str], value: str) -> None:
    existing = headers.get("Vary")
    if not existing:
        headers["Vary"] = value
        return
    parts = [part.strip() for part in existing.split(",") if part.strip()]
    if value not in parts:
        parts.append(value)
    headers["Vary"] = ", ".join(parts)


def apply_tile_cors_headers(
    headers: dict[str, str],
    *,
    origin: str,
    allow_headers: str,
    expose_headers: str,
) -> None:
    headers["Access-Control-Allow-Origin"] = origin
    headers["Access-Control-Allow-Methods"] = "GET,HEAD,OPTIONS"
    headers["Access-Control-Allow-Headers"] = allow_headers
    headers["Access-Control-Expose-Headers"] = expose_headers
    headers["Access-Control-Max-Age"] = "3600"
    append_vary_header(headers, "Origin")

