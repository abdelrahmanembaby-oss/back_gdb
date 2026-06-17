from __future__ import annotations

import math
from typing import Any


def _normalize_bounds_wgs84(raw: Any) -> list[float] | None:
    if not isinstance(raw, list):
        return None

    if len(raw) == 4:
        out: list[float] = []
        for value in raw:
            if value is None:
                return None
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return None
            if math.isnan(numeric) or math.isinf(numeric):
                return None
            out.append(numeric)
        return out

    if (
        len(raw) == 2
        and all(isinstance(p, list) and len(p) == 2 for p in raw)
        and all(isinstance(v, (int, float)) for p in raw for v in p)
    ):
        return [float(raw[0][0]), float(raw[0][1]), float(raw[1][0]), float(raw[1][1])]

    return None


def _first_source(cfg: dict[str, Any]) -> dict[str, Any]:
    maplibre = cfg.get("maplibre") or {}
    sources = maplibre.get("sources") or {}
    if not isinstance(sources, dict) or not sources:
        return {}
    first = next(iter(sources.values()))
    return first if isinstance(first, dict) else {}


def serialize_map_config(
    cfg: dict[str, Any],
    *,
    map_id: str,
    asset_id: str,
    name: str,
    dataset: str | None = None,
    session_id: str | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> dict[str, Any]:
    res = dict(cfg or {})
    first_src = _first_source(res)
    maplibre = res.get("maplibre") or {}
    layers = maplibre.get("layers") or []
    first_layer = layers[0] if isinstance(layers, list) and layers else {}

    bounds_wgs84 = (
        _normalize_bounds_wgs84(res.get("bounds_wgs84"))
        or _normalize_bounds_wgs84(first_src.get("bounds_wgs84"))
        or _normalize_bounds_wgs84(first_src.get("bounds"))
        or _normalize_bounds_wgs84(res.get("bounds"))
    )

    res["id"] = map_id
    res["asset_id"] = res.get("asset_id") or asset_id
    res["name"] = res.get("name") or name
    res["dataset"] = dataset or res.get("dataset") or "Unknown"
    if session_id is not None:
        res["session_id"] = session_id

    if created_at is not None:
        res["created_at"] = created_at
    if updated_at is not None:
        res["updated_at"] = updated_at

    if bounds_wgs84 is not None:
        res["bounds_wgs84"] = bounds_wgs84

    if first_src:
        for key in ("minzoom", "maxzoom"):
            if first_src.get(key) is not None:
                res[key] = first_src.get(key)

    if not res.get("tile_source_layer") and isinstance(first_layer, dict):
        res["tile_source_layer"] = first_layer.get("source-layer")

    from app.constants.assets import PRIMARY_FID

    res["join_field"] = res.get("join_field") or PRIMARY_FID

    return res


def serialize_map_config_record(map_config: Any) -> dict[str, Any]:
    asset = getattr(map_config, "asset", None)
    return serialize_map_config(
        dict(getattr(map_config, "config", {}) or {}),
        map_id=str(map_config.id),
        asset_id=str(map_config.asset_id),
        name=getattr(map_config, "name", ""),
        dataset=getattr(asset, "name", None),
        session_id=str(map_config.session_id),
        created_at=getattr(map_config, "created_at", None).isoformat() if getattr(map_config, "created_at", None) else None,
        updated_at=getattr(map_config, "updated_at", None).isoformat() if getattr(map_config, "updated_at", None) else None,
    )
