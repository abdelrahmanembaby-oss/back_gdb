"""Vector conversion helpers."""

from __future__ import annotations

import functools
import json
import re
import subprocess
from pathlib import Path
from typing import Optional, Union, Callable

import geopandas as gpd
import pyarrow.parquet as pq
import pyogrio

from app.core.logging import logger
from app.core.execution.diagnostics import run_checked_subprocess
from app.services.gis.vector.crs import normalize_crs
from app.services.gis.vector.metadata import inspect_vector_source_state, parse_geoparquet_footer
from app.utils.serialization import json_loads

_GRIIDAI_FID = "griidai_fid"


def _is_multipoint_geometry_type(value: object) -> bool:
    text = str(value or "").lower().replace("_", " ").replace("-", " ")
    return "multipoint" in text or "multi point" in text


def _should_explode_multipoint(geometry_types: object) -> bool:
    values = geometry_types if isinstance(geometry_types, list) else [geometry_types]
    return any(_is_multipoint_geometry_type(value) for value in values)


def _m_strip_dim_arg(file_path: Path, layer_name: Optional[str]) -> list[str]:
    """Return the ogr2ogr -dim flag needed to strip M coordinates, preserving Z if present.

    Returns ["-dim", "XYZ"] if the layer has Z+M, ["-dim", "XY"] if M only, or [] if no M.
    """
    try:
        from osgeo import ogr
        ds = ogr.Open(str(file_path))
        if not ds:
            return []
        lyr = ds.GetLayerByName(layer_name) if layer_name else ds.GetLayer(0)
        if not lyr:
            ds = None
            return []
        geom_type = lyr.GetGeomType()
        has_m = bool(ogr.GT_HasM(geom_type))
        has_z = bool(ogr.GT_HasZ(geom_type))
        ds = None
        if not has_m:
            return []
        return ["-dim", "XYZ"] if has_z else ["-dim", "XY"]
    except Exception:
        return []


@functools.lru_cache(maxsize=1)
def ogr_cli_parquet_available() -> bool:
    """Return True only if the system ogr2ogr CLI has the Parquet driver."""
    try:
        process = subprocess.run(
            ["ogrinfo", "--formats"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return bool(re.search(r"\bParquet\b", process.stdout))
    except Exception:
        return False


def get_geoparquet_metadata(file_path: Union[Path, str]) -> Optional[dict]:
    """Extract and parse the `geo` metadata key from a Parquet footer."""
    try:
        parsed = parse_geoparquet_footer(file_path)
        file_str = str(file_path)
        if file_str.startswith("/vsigs/"):
            import pyarrow.fs as pafs
            gcs_path = file_str[len("/vsigs/"):]
            filesystem = pafs.GcsFileSystem()
            pf = pq.ParquetFile(gcs_path, filesystem=filesystem)
        else:
            pf = pq.ParquetFile(file_path)
        kv = pf.metadata.metadata or {}
        geo_raw = kv.get(b"geo") or kv.get("geo")
        if not geo_raw:
            return None
        geo_json = json_loads(geo_raw.decode("utf-8", errors="replace") if isinstance(geo_raw, bytes) else str(geo_raw)) if geo_raw else {}
        
        # Authoritative column detection
        from app.services.duckdb_service import duckdb_service
        primary_column = duckdb_service.detect_geometry_column({
            "schema": geo_json.get("columns") or parsed.get("schema") or {},
            "geom_col": geo_json.get("primary_column") or parsed.get("primary_column")
        })

        columns = dict(geo_json.get("columns") or {})
        primary_meta = dict(columns.get(primary_column) or {})
        if parsed.get("crs") and primary_meta.get("crs") is None:
            primary_meta["crs"] = parsed["crs"]
        if parsed.get("bbox") and primary_meta.get("bbox") is None:
            primary_meta["bbox"] = parsed["bbox"]
        if parsed.get("geometry_types") and not primary_meta.get("geometry_types"):
            primary_meta["geometry_types"] = parsed["geometry_types"]
        columns[primary_column] = primary_meta
        if geo_json or primary_meta:
            return {
                **geo_json,
                "primary_column": primary_column,
                "columns": columns,
            }
        return None
    except Exception:
        return None


def is_geoparquet(file_path: Path) -> bool:
    """Check if a parquet file is a valid GeoParquet by inspecting its footer."""
    if file_path.suffix.lower() != ".parquet":
        return False
    geo = get_geoparquet_metadata(file_path)
    if not geo:
        return False
    return bool(geo.get("primary_column") or geo.get("columns"))


def _repair_missing_geoparquet_crs(file_path: Path, source_crs: str) -> None:
    """Patch GeoParquet footer metadata when a producer omitted the CRS entry."""
    try:
        reader = pq.ParquetFile(file_path)
        existing_meta = dict(reader.schema_arrow.metadata or {})
        raw_geo = existing_meta.get(b"geo") or existing_meta.get("geo")
        if not raw_geo:
            return

        geo = json_loads(raw_geo.decode("utf-8") if isinstance(raw_geo, bytes) else str(raw_geo))
        if not isinstance(geo, dict):
            return

        # Authoritative column detection
        from app.services.duckdb_service import duckdb_service
        primary_column = duckdb_service.detect_geometry_column(geo)
        columns = geo.get("columns") or {}
        col_meta = columns.get(primary_column)
        if not isinstance(col_meta, dict):
            return
        if col_meta.get("crs") is not None:
            return

        from pyproj import CRS as ProjCRS

        crs_json = ProjCRS.from_user_input(source_crs).to_json_dict()
        col_meta["crs"] = crs_json
        if not geo.get("version"):
            # DuckDB expects a GeoParquet version field. Preserve the original
            # footer structure and only backfill the minimum required version.
            geo["version"] = "1.0.0"

        existing_meta[b"geo"] = json.dumps(geo).encode("utf-8")
        patched_schema = reader.schema_arrow.with_metadata(existing_meta)

        tmp_path = file_path.with_suffix(f"{file_path.suffix}.tmp")
        writer = pq.ParquetWriter(tmp_path, patched_schema, compression="zstd", write_statistics=True)
        try:
            for batch in reader.iter_batches():
                writer.write_batch(batch)
        finally:
            writer.close()
        tmp_path.replace(file_path)
        logger.info(f"Repaired missing GeoParquet CRS footer for {file_path.name} using source CRS {source_crs}")
    except Exception as exc:
        logger.warning(f"Failed to repair missing GeoParquet CRS for {file_path.name}: {exc}")


def convert_layer_to_geoparquet(
    file_path: Path,
    out_path: Path,
    layer_name: Optional[str],
    source_crs_override: Optional[str] = None,
    report_progress: Optional[Callable[[str, float], None]] = None,
    progress_start: float = 0.0,
    progress_end: float = 0.0,
) -> Path:
    """Convert any vector layer to canonical GeoParquet with griidai_fid."""
    def _report(msg: str, pct: float) -> None:
        if report_progress and progress_end > progress_start:
            report_progress(msg, round(pct, 1))

    _report("Checking your dataset...", progress_start)
    inspection = inspect_vector_source_state(file_path, layer_name, source_crs_override)
    actual_layer_name = inspection["layer_name"]
    src_crs = inspection.get("crs")
    source_has_fid = bool(inspection.get("has_fid"))
    has_fid = source_has_fid
    explode_multipoint = _should_explode_multipoint(inspection.get("geometry_types"))

    # Always regenerate griidai_fid — never trust whatever the source file has.
    # Passing through an existing column silently fails when it contains non-unique
    # values (e.g. all-zero exports from QGIS/ArcGIS), collapsing all feature states.
    has_fid = False

    if not src_crs:
        raise ValueError(f"Spatial layer '{actual_layer_name}' in '{file_path.name}' is missing CRS")

    if ogr_cli_parquet_available() and not source_has_fid and not explode_multipoint:
        _report("Preparing your dataset...", progress_start + (progress_end - progress_start) * 0.25)
        lco_args = [
            "-lco", "COMPRESSION=ZSTD", "-lco", "COMPRESSION_LEVEL=1",
            "-lco", "WRITE_COVERING_BBOX=YES", "-lco", "ROW_GROUP_SIZE=50000",
            "-lco", "SORT_BY_BBOX=YES",
        ]
        if not has_fid:
            lco_args += ["-lco", f"FID={_GRIIDAI_FID}"]

        dim_args: list[str] = []
        if file_path.suffix.lower() != ".parquet":
            dim_args = _m_strip_dim_arg(file_path, actual_layer_name)
            if dim_args:
                logger.info(f"[conversion] Measured (M) geometry detected in '{file_path.name}' — stripping M, output dim: {dim_args[1]}")

        # For Parquet sources, ogr2ogr infers the layer from the filename stem.
        # Passing an artifact-derived layer name (e.g. "PredictionPoints") when the
        # file on disk is "output.parquet" (stem = "output") causes:
        #   ERROR 1: Couldn't fetch requested layer 'PredictionPoints'!
        # So omit the layer argument for Parquet inputs — ogr2ogr auto-detects the single layer.
        if file_path.suffix.lower() == ".parquet":
            cmd = ["ogr2ogr", "-f", "Parquet"] + dim_args + [str(out_path), str(file_path)] + lco_args
        else:
            cmd = ["ogr2ogr", "-f", "Parquet"] + dim_args + [str(out_path), str(file_path), actual_layer_name] + lco_args
        run_checked_subprocess(cmd, phase="subprocess_conversion")
        _report("Finishing your dataset...", progress_start + (progress_end - progress_start) * 0.85)
        _repair_missing_geoparquet_crs(out_path, src_crs)
        _report("Dataset ready.", progress_end)
        return out_path

    # Geopandas fallback
    if file_path.suffix.lower() == ".parquet":
        _report("Loading your dataset...", progress_start + (progress_end - progress_start) * 0.25)
        gdf = gpd.read_parquet(file_path)
    else:
        _report("Loading your dataset...", progress_start + (progress_end - progress_start) * 0.25)
        if _m_strip_dim_arg(file_path, layer_name):
            logger.info(f"[conversion] Measured (M) geometry detected in '{file_path.name}' — stripping M coordinates for GeoParquet output")
        gdf = pyogrio.read_dataframe(str(file_path), layer=layer_name)

    if not isinstance(gdf, gpd.GeoDataFrame):
        raise ValueError(f"Layer '{actual_layer_name}' in '{file_path.name}' is not spatial")

    if gdf.crs is None and src_crs:
        gdf = gdf.set_crs(src_crs, allow_override=True)

    _report("Preparing records...", progress_start + (progress_end - progress_start) * 0.55)
    if explode_multipoint and not gdf.empty:
        before_count = len(gdf)
        gdf = gdf.explode(index_parts=False, ignore_index=True)
        gdf = gdf[gdf.geometry.notna()]
        logger.info(
            "[conversion] exploded multipoint layer '%s': %s feature rows -> %s point rows",
            actual_layer_name,
            before_count,
            len(gdf),
        )
    existing_fid_cols = [col for col in gdf.columns if str(col).lower() == _GRIIDAI_FID]
    if existing_fid_cols:
        gdf = gdf.drop(columns=existing_fid_cols)
    gdf.insert(0, _GRIIDAI_FID, range(len(gdf)))
    # Cast unsigned integer columns to signed Int64 — pyogrio reads some shapefile integer
    # fields as uint32/uint64, which PyArrow writes as UBIGINT. DuckDB then rejects any
    # negative values in those columns with "Information loss on integer cast".
    uint_cols = gdf.select_dtypes(include=["uint8", "uint16", "uint32", "uint64"]).columns
    for col in uint_cols:
        gdf[col] = gdf[col].astype("Int64")
    _report("Saving your dataset...", progress_start + (progress_end - progress_start) * 0.75)
    gdf.to_parquet(out_path, index=False, compression="zstd")
    del gdf
    _report("Dataset ready.", progress_end)
    return out_path
