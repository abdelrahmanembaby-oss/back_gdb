"""Shared source-inspection helpers for non-Parquet vector datasets."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pyogrio

from app.services.gis.vector.crs import normalize_crs, reproject_bounds_to_wgs84
from app.utils.schema import normalize_schema_types
from app.services.duckdb_service import duckdb_service


def list_vector_layer_names(file_path: Path | str) -> list[str]:
    """Return layer names for a vector source."""
    path_str = str(file_path)
    layers = pyogrio.list_layers(path_str)

    if getattr(layers, "ndim", 1) > 1:
        return layers[:, 0].tolist()
    return [str(layers[0])]


def read_vector_layer_info(file_path: Path | str, layer_name: str | None) -> dict[str, Any]:
    """Read one vector layer and normalize pyogrio output into plain Python types."""
    path_str = str(file_path)
    info = pyogrio.read_info(path_str, layer=layer_name)
    raw_crs = info.get("crs")
    normalized_crs = normalize_crs(raw_crs) or (str(raw_crs) if raw_crs is not None else None)
    raw_bounds = info.get("total_bounds")
    bounds = list(raw_bounds) if raw_bounds is not None else None
    fields = info.get("fields")
    dtypes = info.get("dtypes")
    field_names = [str(n) for n in (fields.tolist() if hasattr(fields, "tolist") else (fields if fields is not None else []))]
    dtype_names = [str(d) for d in (dtypes.tolist() if hasattr(dtypes, "tolist") else (dtypes if dtypes is not None else []))]

    # Generate ordered schema list
    full_schema = normalize_schema_types([{"name": name, "type": dtype} for name, dtype in zip(field_names, dtype_names, strict=False)])
    
    # Identify geometry columns
    geom_type = info.get("geometry_types") or info.get("geometry_type")
    # If it's a single string, wrap it in a list for consistency
    geometry_types = [geom_type] if isinstance(geom_type, str) else (geom_type or [])
    
    # Pyogrio usually doesn't include the geometry column in fields, but we add it if it's there
    all_geom_names = set(duckdb_service.detect_geometry_columns({"schema": full_schema}))
    
    non_geom = [item for item in full_schema if item["name"] not in all_geom_names]
    geom = [item for item in full_schema if item["name"] in all_geom_names]
    
    # If pyogrio provides a geometry type but no explicit geometry column in fields, 
    # we don't invent one here as DuckDB/GeoPandas will handle the actual data.
    # But if we found one, we move it to the end.
    ordered_schema = non_geom + geom

    return {
        "layer_name": info.get("layer_name") or layer_name or Path(str(file_path)).stem,
        "driver": info.get("driver"),
        "crs": normalized_crs,
        "raw_crs": raw_crs,
        "geometry_types": geometry_types,
        "feature_count": info.get("features"),
        "bounds": bounds,
        "bounds_wgs84": reproject_bounds_to_wgs84(bounds, normalized_crs) if bounds is not None and normalized_crs is not None else None,
        "schema": ordered_schema,
        "field_names": field_names,
        "encoding": info.get("encoding"),
    }
