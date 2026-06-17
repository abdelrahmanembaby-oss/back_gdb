"""Shared helpers for resolving vector tile layer names."""

from __future__ import annotations

from typing import Any, Mapping, Optional


def resolve_tile_source_layer(
    *,
    pmtiles_file: Optional[Mapping[str, Any]] = None,
    pmtiles_meta: Optional[Mapping[str, Any]] = None,
    asset_id: Optional[str] = None,
) -> str:
    """Resolve the MapLibre source-layer for a vector tile source.

    Rules:
    - PMTiles uses the pmtiles file metadata layer_name when present.
    - Fallback to pmtiles meta, then asset_id, then "default".
    """
    layer_name = None
    if pmtiles_file:
        layer_name = (pmtiles_file.get("metadata_") or {}).get("layer_name")
    if not layer_name and pmtiles_meta:
        layer_name = pmtiles_meta.get("layer_name")
    if not layer_name and asset_id:
        layer_name = asset_id
    return layer_name or "default"
