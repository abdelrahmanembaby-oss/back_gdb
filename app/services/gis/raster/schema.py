"""Canonical raster metadata schema helpers."""

from __future__ import annotations

from typing import Any, Dict, Optional


def _ensure_dict(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return dict(meta or {})


def get_raster_facts(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return _ensure_dict(_ensure_dict(meta).get("raster_facts"))


def set_raster_facts(meta: Dict[str, Any], facts: Dict[str, Any]) -> Dict[str, Any]:
    out = _ensure_dict(meta)
    out["raster_facts"] = _ensure_dict(facts)
    return out


def get_visuals(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return _ensure_dict(_ensure_dict(meta).get("visuals"))


def set_visuals(meta: Dict[str, Any], visuals: Dict[str, Any]) -> Dict[str, Any]:
    out = _ensure_dict(meta)
    out["visuals"] = _ensure_dict(visuals)
    return out


def build_raster_asset_metadata(
    *,
    raster_facts: Dict[str, Any],
    visuals: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "raster_facts": _ensure_dict(raster_facts),
    }
    if visuals:
        meta["visuals"] = _ensure_dict(visuals)
    return meta


def build_raster_file_metadata(
    *,
    file_facts: Dict[str, Any],
    bands: Optional[list[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "file_facts": _ensure_dict(file_facts),
    }
    if bands is not None:
        meta["bands"] = bands
    return meta
