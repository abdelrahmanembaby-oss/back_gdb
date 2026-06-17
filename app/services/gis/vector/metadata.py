"""Canonical metadata builders and extractors for vector assets and files."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, Optional

from app.constants.assets import AssetKind
from app.core.logging import logger
from app.services.gis.vector.crs import normalize_crs, reproject_bounds_to_wgs84
from app.services.gis.vector.source_info import read_vector_layer_info
from app.services.duckdb_service import duckdb_service
from app.utils.serialization import json_loads
from app.utils.schema import normalize_schema_types

# Error codes emitted by discover_vector_source that indicate permanent, non-retryable failures.
# Add new codes here when a new structured error type is introduced in discovery.py.
_PERMANENT_ERROR_CODES: frozenset[str] = frozenset({
    "unsupported_flatgeobuf_version",
})

_GEOMETRY_REWRITE_OPS = {
    "ST_BUFFER",
    "ST_CENTROID",
    "ST_CONVEXHULL",
    "ST_CONCAVEHULL",
    "ST_SIMPLIFY",
    "ST_SIMPLIFYPRESERVETOPOLOGY",
    "ST_ENVELOPE",
    "ST_BOUNDARY",
    "ST_UNION",
    "ST_UNION_AGG",
    "ST_INTERSECTION",
    "ST_INTERSECTION_AGG",
    "ST_DIFFERENCE",
    "ST_SYMDIFFERENCE",
    "ST_MAKEVALID",
    "ST_MULTI",
    "ST_SUBDIVIDE",
}

_GEOMETRY_PREDICATE_OPS = {
    "ST_INTERSECTS",
    "ST_WITHIN",
    "ST_CONTAINS",
    "ST_TOUCHES",
    "ST_CROSSES",
    "ST_OVERLAPS",
    "ST_DISJOINT",
    "ST_DWITHIN",
    "ST_EQUALS",
}


def detect_custom_geometry(sql_query: Optional[str], geom_col: Optional[str]) -> bool:
    """Detect whether SQL rewrites geometry or depends on geometry relationships."""
    if not sql_query:
        return False

    try:
        from sqlglot import parse_one, exp
        parsed = parse_one(sql_query, read="duckdb")
        select = parsed.find(exp.Select)
        if not select:
            return False

        geom_names = {n.lower() for n in [geom_col, "geometry"] if n}
        for expr in select.expressions:
            alias = expr.alias
            if alias and alias.lower() in geom_names:
                if not isinstance(expr.this, exp.Column):
                    return True
                col_name = expr.this.name or ""
                if col_name.lower() not in geom_names:
                    return True

            for func in expr.find_all(exp.Func):
                func_name = (func.sql_name() or "").upper()
                if func_name in _GEOMETRY_REWRITE_OPS:
                    return True

    except Exception as e:
        logger.warning(f"[geometry-detect] sqlglot parsing failed: {e}")

    return False


def resolve_render_geometry_type(*metadata_sources: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return a single canonical geometry type for frontend rendering contracts."""
    for metadata in metadata_sources:
        if not metadata:
            continue
        geometry_types = metadata.get("geometry_types") or []
        if geometry_types:
            return str(geometry_types[0])
    return None



def _normalize_vector_source_path(file_path: Path | str) -> Path | str:
    file_str = str(file_path)
    if file_str.startswith(("gs://", "gcss://")):
        from app.services.gis.raster.metadata import configure_gdal_gcs_auth

        configure_gdal_gcs_auth()
        return file_str.replace("gcss://", "gs://").replace("gs://", "/vsigs/")
    return file_path


def inspect_vector_source_state(
    file_path: Path | str,
    layer_name: Optional[str] = None,
    source_crs_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Return the shared CRS/bounds/readiness view used by scout and preprocess."""
    normalized_path = _normalize_vector_source_path(file_path)
    local_ref = Path(str(normalized_path).rstrip("/"))
    normalized_override = normalize_crs(source_crs_override) or source_crs_override

    if local_ref.suffix.lower() == ".parquet":
        parsed = parse_geoparquet_footer(normalized_path)
        schema = parsed.get("schema", {})
        resolved_crs = parsed.get("crs") or normalized_override
        bounds_wgs84 = parsed.get("bounds_wgs84")
        
        from app.utils.schema import normalize_schema_to_list
        field_names = normalize_schema_to_list(schema)

        return {
            # Parquet is always single-layer; its layer name is the filename stem.
            # The caller-supplied layer_name is an output/display name — never a source
            # layer selector — so it must not be used here.
            "layer_name": parsed.get("layer_name") or local_ref.stem,
            "driver": "GeoParquet",
            "crs": resolved_crs,
            "geometry_types": parsed.get("geometry_types", []),
            "feature_count": parsed.get("feature_count", 0),
            "bounds": parsed.get("native_bbox") or parsed.get("bbox"),
            "bounds_wgs84": bounds_wgs84,
            "schema": schema,
            "field_names": field_names,
            "has_fid": "griidai_fid" in {str(name).lower() for name in field_names},
            "is_geoparquet": True,
            "has_footer_crs": parsed.get("crs") is not None,
        }

    info = read_vector_layer_info(normalized_path, layer_name)
    resolved_crs = info.get("crs") or normalized_override
    bounds = info.get("bounds")
    bounds_wgs84 = info.get("bounds_wgs84")
    if not bounds_wgs84 and bounds and resolved_crs:
        bounds_wgs84 = reproject_bounds_to_wgs84(bounds, resolved_crs)
    field_names = info.get("field_names", [])
    return {
        **info,
        "crs": resolved_crs,
        "bounds_wgs84": bounds_wgs84,
        "has_fid": "griidai_fid" in {str(name).lower() for name in field_names},
        "is_geoparquet": False,
        "has_footer_crs": False,
    }


def parse_geoparquet_footer(file_path: Path | str) -> Dict[str, Any]:
    """Parse GeoParquet footer metadata once and return raw normalized facts."""
    file_str = str(file_path)
    is_cloud = file_str.startswith("/vsigs/")
    parsed: Dict[str, Any] = {
        "path": file_str,
        "name": Path(file_str).stem,
        "driver": "GeoParquet",
        "feature_count": 0,
        "primary_column": "geometry",
        "crs": None,
        "bbox": None,
        "native_bbox": None,
        "bounds_wgs84": None,
        "geometry_types": [],
        "schema": {},
    }

    pf = None
    try:
        if is_cloud:
            import pyarrow.fs as pafs
            import pyarrow.parquet as pq

            gcs_path = file_str[len("/vsigs/"):]
            filesystem = pafs.GcsFileSystem()
            pf = pq.ParquetFile(gcs_path, filesystem=filesystem)
        else:
            import pyarrow.parquet as pq

            pf = pq.ParquetFile(Path(file_path))

        parsed["feature_count"] = pf.metadata.num_rows
        schema = pf.schema_arrow
        kv = pf.metadata.metadata or {}
        geo_raw = kv.get(b"geo") or kv.get("geo")

        col_meta: Dict[str, Any] = {}
        if geo_raw:
            geo_json = json_loads(geo_raw.decode("utf-8") if isinstance(geo_raw, bytes) else geo_raw)
            parsed["primary_column"] = geo_json.get("primary_column", "geometry")
            col_meta = geo_json.get("columns", {}).get(parsed["primary_column"], {}) or {}
            crs_info = col_meta.get("crs")
            if crs_info:
                parsed["crs"] = normalize_crs(crs_info) or str(crs_info)
            bbox = col_meta.get("bbox")
            if bbox and len(bbox) in (4, 6):
                # 3D GeoParquet bbox is [xmin, ymin, zmin, xmax, ymax, zmax] — skip Z values
                if len(bbox) == 6:
                    parsed["bbox"] = [float(bbox[0]), float(bbox[1]), float(bbox[3]), float(bbox[4])]
                else:
                    parsed["bbox"] = [float(v) for v in bbox]
                parsed["native_bbox"] = parsed["bbox"]
                if parsed["crs"] and parsed["crs"] != "EPSG:4326":
                    parsed["bounds_wgs84"] = reproject_bounds_to_wgs84(parsed["bbox"], parsed["crs"])
                elif parsed["crs"] == "EPSG:4326":
                    parsed["bounds_wgs84"] = parsed["bbox"]
            geom_types = col_meta.get("geometry_types", [])
            if geom_types:
                parsed["geometry_types"] = geom_types

        # Generate ordered schema list
        full_schema = normalize_schema_types([{"name": field.name, "type": str(field.type)} for field in schema])
        
        # Move geometry columns to the end (centralized detection)
        all_geom_names = set(duckdb_service.detect_geometry_columns({"schema": full_schema}))
        non_geom = [item for item in full_schema if item["name"] not in all_geom_names]
        geom = [item for item in full_schema if item["name"] in all_geom_names]
        
        parsed["schema"] = non_geom + geom
    except Exception as e:
        logger.warning(f"parse_geoparquet_footer failed for {Path(file_str).name}: {e}")

    # Fallback chain: footer missing geometry_types or bounds_wgs84
    needs_geom_type = not parsed["geometry_types"]
    needs_bounds = not parsed["bounds_wgs84"]

    def _apply_native_bbox(native_bbox: list) -> None:
        parsed["native_bbox"] = native_bbox
        if parsed["crs"] and parsed["crs"] != "EPSG:4326":
            parsed["bounds_wgs84"] = reproject_bounds_to_wgs84(native_bbox, parsed["crs"])
        elif parsed["crs"] == "EPSG:4326":
            parsed["bounds_wgs84"] = native_bbox

    if needs_geom_type or needs_bounds:
        # 1. OGR — works natively with /vsigs/ when Parquet driver is compiled in
        try:
            from osgeo import ogr
            ds = ogr.Open(file_str)
            if ds:
                lyr = ds.GetLayer(0)
                if lyr:
                    if needs_bounds:
                        minx, maxx, miny, maxy = lyr.GetExtent()
                        if all(math.isfinite(v) for v in (minx, maxx, miny, maxy)):
                            _apply_native_bbox([minx, miny, maxx, maxy])
                    if needs_geom_type:
                        geom_type = lyr.GetGeomType()
                        if geom_type and geom_type != ogr.wkbUnknown:
                            parsed["geometry_types"] = [ogr.GeometryTypeToName(geom_type)]
                ds = None
        except Exception as e:
            logger.debug(f"OGR footer fallback probe failed for {Path(file_str).name}: {e}")

    # 2. PyArrow geometry_bbox column — fast fallback when OGR Parquet driver unavailable.
    #    Our pipeline writes per-row bbox structs (XMIN/YMIN/XMAX/YMAX); compute extent
    #    by aggregating min/max — no geometry decoding needed.
    if needs_bounds and not parsed["bounds_wgs84"] and pf is not None:
        try:
            import pyarrow.compute as pc
            schema_names = {f.name for f in pf.schema_arrow}
            if "geometry_bbox" in schema_names:
                table = pf.read(columns=["geometry_bbox"])
                col = table["geometry_bbox"]
                minx = pc.min(pc.struct_field(col, "xmin")).as_py()
                miny = pc.min(pc.struct_field(col, "ymin")).as_py()
                maxx = pc.max(pc.struct_field(col, "xmax")).as_py()
                maxy = pc.max(pc.struct_field(col, "ymax")).as_py()
                if all(v is not None and math.isfinite(v) for v in (minx, miny, maxx, maxy)):
                    _apply_native_bbox([minx, miny, maxx, maxy])
        except Exception as e:
            logger.debug(f"PyArrow bbox fallback probe failed for {Path(file_str).name}: {e}")

    return parsed


def extract_geoparquet_metadata(file_path: Path | str) -> Dict[str, Any]:
    """Extract layered metadata for a GeoParquet file or URI."""
    path_ref = Path(str(file_path))
    results: Dict[str, Any] = {"layers": []}
    parsed = inspect_vector_source_state(file_path)
    results["feature_count"] = parsed.get("feature_count", 0)
    results["crs"] = parsed.get("crs")
    results["bounds_wgs84"] = parsed.get("bounds_wgs84")
    results["geometry_types"] = parsed.get("geometry_types", [])
    results["schema"] = parsed.get("schema", {})
    results["layers"].append(
        {
            "name": path_ref.stem,
            "crs": parsed.get("crs"),
            "feature_count": parsed.get("feature_count"),
            "geometry_types": parsed.get("geometry_types", []),
            "bounds_wgs84": parsed.get("bounds_wgs84"),
            "schema": parsed.get("schema", {}),
        }
    )
    results["layer_count"] = 1
    return results


def canonical_geoparquet_metadata(
    path: Path | str,
    layer_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Extract the canonical flat metadata schema from a local GeoParquet file."""
    local_path = Path(str(path))
    parsed = inspect_vector_source_state(path, layer_name=layer_name)
    
    from app.constants.assets import PRIMARY_FID
    schema = parsed.get("schema", [])
    
    # Identify if the primary FID exists in the discovered fields
    field_names = parsed.get("field_names") or []
    has_fid = PRIMARY_FID.lower() in {str(name).lower() for name in field_names}

    result: Dict[str, Any] = {
        "layer_name": layer_name or local_path.stem,
        "crs": parsed.get("crs"),
        "bounds_wgs84": parsed.get("bounds_wgs84"),
        "geometry_types": parsed.get("geometry_types", []),
        "feature_count": parsed.get("feature_count", 0),
        "join_field": PRIMARY_FID if has_fid else None,
        "schema": schema,
    }
    return result


def extract_vector_metadata(file_path: Path | str) -> Dict[str, Any]:
    """Extract metadata from vector sources, including layered containers."""
    path_ref = Path(str(file_path))

    if str(file_path).startswith("/vsigs/"):
        from app.services.gis.raster.metadata import configure_gdal_gcs_auth as _configure_gdal_gcs_auth

        _configure_gdal_gcs_auth()

    if path_ref.suffix.lower() == ".parquet":
        return extract_geoparquet_metadata(file_path)

    from app.services.gis.vector.discovery import discover_vector_source

    try:
        discovery = discover_vector_source(path_ref)

        if discovery.errors and not discovery.layers:
            is_permanent = any(
                e.split(":")[0].strip() in _PERMANENT_ERROR_CODES
                for e in discovery.errors
            )
            return {"error": "; ".join(discovery.errors), "permanent_error": is_permanent}

        layers = [
            {
                "name": layer.layer_name,
                "crs": layer.crs,
                "feature_count": layer.feature_count,
                "geometry_types": layer.geometry_types,
                "bounds_wgs84": layer.bounds_wgs84,
                "schema": layer.schema,
            }
            for layer in discovery.layers
        ]
        results = {
            "layers": layers,
            "layer_count": len(layers),
        }
        if layers:
            results["feature_count"] = layers[0].get("feature_count")
            results["crs"] = layers[0].get("crs")
            results["bounds_wgs84"] = layers[0].get("bounds_wgs84")
            results["geometry_types"] = layers[0].get("geometry_types", [])
            results["schema"] = layers[0].get("schema", {})
        return results
    except Exception as e:
        return {"error": f"Failed to extract metadata: {e}"}



def build_vector_asset_metadata(parquet_path: Path, *, layer_name: str) -> Dict[str, Any]:
    """Return canonical asset metadata for a physical vector layer asset."""
    return canonical_geoparquet_metadata(parquet_path, layer_name=layer_name)


def build_vector_viz_file_metadata(asset_id: str, pmtiles_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Metadata persisted on the PMTiles file slot."""
    return {
        "layer_name": pmtiles_meta.get("layer_name") or asset_id,
        "minzoom": pmtiles_meta.get("minzoom"),
        "maxzoom": pmtiles_meta.get("maxzoom"),
        "center": pmtiles_meta.get("center"),
        "bounds_wgs84": pmtiles_meta.get("bounds_wgs84"),
        "geometry_types": pmtiles_meta.get("geometry_types") or [],
    }


def merge_asset_metadata(
    existing: Optional[Dict[str, Any]],
    incoming: Optional[Dict[str, Any]],
    *,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    """Schema-aware metadata merge that preserves stable facts by default."""
    existing = dict(existing or {})
    incoming = dict(incoming or {})

    if not existing:
        return incoming
    if not incoming:
        return existing

    if kind != AssetKind.VECTOR.value:
        merged = existing.copy()
        merged.update(incoming)
        return merged

    merged = existing.copy()
    for key in (
        "crs",
        "bounds_wgs84",
        "geometry_types",
        "join_field",
        "schema",
        "feature_count",
    ):
        if key in incoming:
            merged.pop(key, None)

    for key, value in incoming.items():
        if value is None:
            continue
        if value == [] and merged.get(key):
            continue
        merged[key] = value
    return merged
