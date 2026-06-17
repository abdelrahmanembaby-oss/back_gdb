from __future__ import annotations

from urllib.parse import urlparse

from .auth import split_csv


def normalize_origin(origin: str) -> str | None:
    candidate = origin.strip().lower()
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def parse_allowed_origins(value: str | None) -> tuple[str, ...]:
    normalized = []
    for raw in split_csv(value):
        origin = normalize_origin(raw)
        if origin:
            normalized.append(origin)
    return tuple(normalized)


def parse_allowed_referer_hosts(value: str | None) -> tuple[str, ...]:
    hosts: list[str] = []
    for raw in split_csv(value):
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        if parsed.hostname:
            hosts.append(parsed.hostname.lower())
    return tuple(hosts)


def resolve_request_origin(
    *,
    origin_header: str | None,
    referer_header: str | None,
    allowed_origins: tuple[str, ...],
    allowed_referer_hosts: tuple[str, ...],
) -> str | None:
    allowed_origin_set = set(allowed_origins)
    normalized_origin = normalize_origin(origin_header or "")
    if normalized_origin:
        return normalized_origin if normalized_origin in allowed_origin_set else None

    referer = (referer_header or "").strip()
    if not referer:
        return None

    parsed_referer = urlparse(referer)
    referer_origin = normalize_origin(f"{parsed_referer.scheme}://{parsed_referer.netloc}")
    if referer_origin and referer_origin in allowed_origin_set:
        return referer_origin

    referer_host = parsed_referer.hostname.lower() if parsed_referer.hostname else ""
    if not referer_host:
        return None

    if allowed_referer_hosts and referer_host not in set(allowed_referer_hosts):
        return None

    for allowed_origin in allowed_origins:
        parsed_allowed = urlparse(allowed_origin)
        if parsed_allowed.hostname and parsed_allowed.hostname.lower() == referer_host:
            return allowed_origin

    return None
