from __future__ import annotations

from typing import Any

from app.services.gis.vector.delta_layer import build_schema_projection_sql


def _delta_layer_has_row_sidecars(metadata: dict[str, Any] | None) -> bool:
    meta = metadata or {}
    runtime = meta.get("tile_runtime") if isinstance(meta.get("tile_runtime"), dict) else {}
    delta = meta.get("delta_layer") or runtime.get("delta_layer") or {}
    paths = delta.get("paths") if isinstance(delta.get("paths"), dict) else {}
    return bool(paths.get("updates") or paths.get("deletes") or paths.get("inserts"))


def _attribute_projection_sql(metadata: dict[str, Any]) -> str:
    runtime = metadata.get("tile_runtime") if isinstance(metadata.get("tile_runtime"), dict) else {}
    delta = runtime.get("delta_layer") or metadata.get("delta_layer") or {}
    schema = runtime.get("runtime_schema") or metadata.get("schema") or []
    available = {
        str(item.get("name"))
        for item in schema
        if isinstance(item, dict) and item.get("name")
    }
    return build_schema_projection_sql(schema=schema, delta_layer=delta, available_columns=available)


def _select_runtime_storage_paths(asset, z: int, tile_bbox=None):
    paths = []
    primary = getattr(asset, "geoparquet", None)
    if primary and getattr(primary, "storage_path", None):
        paths.append(primary.storage_path)
    bounds = (getattr(asset, "metadata_", None) or {}).get("bounds_wgs84")
    if tile_bbox and bounds and not _delta_layer_has_row_sidecars(getattr(asset, "metadata_", None)):
        minx, miny, maxx, maxy = bounds
        tminx, tminy, tmaxx, tmaxy = tile_bbox
        if maxx < tminx or minx > tmaxx or maxy < tminy or miny > tmaxy:
            return [], None, None, len(paths), None
    if tile_bbox and bounds and _delta_layer_has_row_sidecars(getattr(asset, "metadata_", None)):
        minx, miny, maxx, maxy = bounds
        tminx, tminy, tmaxx, tmaxy = tile_bbox
        if maxx < tminx or minx > tmaxx or maxy < tminy or miny > tmaxy:
            return [], None, None, len(paths), None
    return paths, None, None, len(paths), None
