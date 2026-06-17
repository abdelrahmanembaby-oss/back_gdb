"""SDK Database Proxy - Thin Client DB access for tools.

This module provides a synchronous, dynamic interface for tools to interact 
with the database via the Backend API.
"""

import threading
from typing import Any
import httpx
from app.core.config import settings
from app.core.logging import logger

_db_client: httpx.Client | None = None
_db_client_lock = threading.Lock()

def _get_db_client() -> httpx.Client:
    global _db_client
    if _db_client is None:
        with _db_client_lock:
            if _db_client is None:
                _db_client = httpx.Client(timeout=30.0)
    return _db_client

class DatabaseProxy:
    """Thin client proxy for database operations.
    
    Uses __getattr__ to dynamically route calls to the internal DB proxy endpoint.
    Supported: get_asset, create_asset, update_asset, get_task, create_task, 
               update_task, get_session, get_user, get_user_roles, etc.
    """

    def __getattr__(self, name: str):
        def wrapper(*args, **kwargs):
            return self._execute(name, *args, **kwargs)
        return wrapper

    def _execute(self, method: str, *args, **kwargs) -> Any:
        """Route all calls to the internal DB proxy endpoint via HTTP."""
        url = f"{settings.app.internal_api_base_url}{settings.app.api_v1_str}/dev/internal/db-proxy"
        headers = {
            "X-Internal-Token": settings.auth.internal_task_update_token,
            "Content-Type": "application/json",
        }

        # Automatically handle UUIDs and other non-JSON types
        from app.utils.serialization import sanitize_json_payload
        payload = {
            "method": method, 
            "args": sanitize_json_payload(list(args)), 
            "kwargs": sanitize_json_payload(kwargs)
        }

        try:
            resp = _get_db_client().post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return data.get("result")
        except Exception as e:
            logger.error(f"SDK Thin-DB call failed for '{method}': {e}")
            raise RuntimeError(f"Database access failed: {str(e)}")

# Singleton instance for tool use
db = DatabaseProxy()
