import math
import json
from datetime import date, datetime
from uuid import UUID
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
from fastapi.encoders import jsonable_encoder


def _sanitize_json_value(value):
    if hasattr(value, "model_dump") and callable(getattr(value, "model_dump")):
        return _sanitize_json_value(value.model_dump())
    if callable(value):
        return str(value)
    if isinstance(value, str):
        # Normalize malformed/surrogate-containing strings before FastAPI/Pydantic
        # attempts UTF-8 encoding for JSON responses.
        return value.replace("\0", "").encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, (set, tuple)):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, np.ndarray):
        return [_sanitize_json_value(v) for v in value.tolist()]
    if isinstance(value, np.generic):
        return _sanitize_json_value(value.item())
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    # Last resort: anything not natively JSON-serializable becomes its string representation.
    # This covers rasterio.CRS, Affine, pyproj.CRS, shapely geometries, enums, timedelta, etc.
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def sanitize_json_payload(payload):
    """Sanitize a payload for JSON serialization.

    Handles UUIDs, datetimes, numpy types, NaNs, and other edge cases
    that standard json.dumps cannot process.
    """
    try:
        encoded = jsonable_encoder(payload)
    except RecursionError:
        encoded = payload
    except Exception:
        encoded = payload
    return _sanitize_json_value(encoded)


def json_dumps(obj: Any, **kwargs) -> str:
    """Standardized JSON serializer for the platform.

    Centralized utility used by SQLAlchemy (JSONB columns), Redis (messaging),
    and API responses to ensure consistent handling of UUIDs, GIS data,
    and hardware metrics.
    """
    return json.dumps(sanitize_json_payload(obj), **kwargs)


def json_loads(s: str | bytes, **kwargs) -> Any:
    """Standardized JSON deserializer for the platform."""
    return json.loads(s, **kwargs)


# Shared character cap for persisted task payloads and agent-facing tool/result text.
TASK_PAYLOAD_MAX_CHARS = 15_000


def cap_task_payload(payload: Any, *, max_chars: int) -> Any:
    """Return payload unchanged if within max_chars; otherwise a truncation notice.

    Prevents unbounded payloads from bloating task.result and the internal
    HumanMessage injected back into the agent graph.
    """
    if not payload:
        return payload
    try:
        rendered = json.dumps(payload, default=str)
    except Exception:
        return payload
    size = len(rendered)
    if size <= max_chars:
        return payload
    return {
        "__truncated__": True,
        "original_size_chars": size,
        "reason": f"Payload exceeded {max_chars:,} character limit and was not stored. Check worker logs.",
    }
