"""SDK Governance Client - Internal policy and usage reporting via API."""

from __future__ import annotations

import threading
from typing import Optional, Any

import httpx

from app.core.config import settings
from app.core.logging import logger

_client: httpx.Client | None = None
_client_lock = threading.Lock()


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = httpx.Client(timeout=10.0)
    return _client


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": settings.auth.internal_task_update_token}


def check_package_policies(packages: list[str]) -> dict[str, dict]:
    """Fetch dependency policy information for packages from backend."""
    if not settings.app.internal_api_base_url or not packages:
        return {}

    url = f"{settings.app.internal_api_base_url.rstrip('/')}{settings.app.api_v1_str}/admin/dependencies/internal/packages/check-policy"
    payload = {"packages": packages}

    try:
        response = _get_client().post(url, json=payload, headers=_internal_headers())
        response.raise_for_status()
        data = response.json()
        items = data.get("items", [])
        return {item["name"]: item for item in items}
    except Exception as e:
        logger.warning(f"[AutoInstall] Failed to fetch package policies: {e}")
        return {}


def report_package_usage(
    packages: list[str],
    *,
    action: str,
    purpose: Optional[str] = None,
    prompt_excerpt: Optional[str] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    version_hints: Optional[dict[str, str]] = None,
) -> None:
    """Report dependency usage events to the backend."""
    if not settings.app.internal_api_base_url or not packages:
        return

    url = f"{settings.app.internal_api_base_url.rstrip('/')}{settings.app.api_v1_str}/admin/dependencies/internal/packages/report-usage"

    payload = {
        "packages": packages,
        "version_hints": version_hints or {},
        "purpose": purpose,
        "prompt_excerpt": prompt_excerpt,
        "action": action,
        "session_id": session_id,
        "user_id": user_id,
    }

    try:
        response = _get_client().post(url, json=payload, headers=_internal_headers())
        response.raise_for_status()
    except Exception as e:
        logger.warning(f"[AutoInstall] Failed to report package usage to API: {e}")
