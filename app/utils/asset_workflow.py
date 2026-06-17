"""Small helpers for MVP workflow ownership flags stored in Asset.metadata_."""

from __future__ import annotations

from typing import Any, Dict, Optional


CATALOG_HANDOFF_KEY = "catalog_handoff_complete"


def mark_catalog_handoff_metadata(metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    updated = dict(metadata or {})
    updated[CATALOG_HANDOFF_KEY] = True
    return updated


def is_catalog_handoff_metadata(metadata: Optional[Dict[str, Any]] = None) -> bool:
    return dict(metadata or {}).get(CATALOG_HANDOFF_KEY) is True
