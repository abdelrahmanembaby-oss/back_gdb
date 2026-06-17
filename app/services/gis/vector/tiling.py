"""Vector tiling helpers."""

from __future__ import annotations

import shlex
import subprocess
import threading
import time
import uuid
import os
import signal
from queue import Empty, Queue
from pathlib import Path
from typing import List, Optional

import geopandas as gpd
import pyarrow.parquet as pq
import pyogrio

from app.core.logging import logger
from app.core.config import settings
from app.core.execution.diagnostics import (
    SubprocessExecutionError,
    run_checked_subprocess_capture,
)
from app.sdk import runtime as sdk_runtime
from app.services.gis.vector.conversion import get_geoparquet_metadata, ogr_cli_parquet_available
from app.services.gis.vector.crs import normalize_crs, reproject_bounds_to_wgs84
from app.utils.serialization import json_loads

_GRIIDAI_FID = "griidai_fid"
_BBOX_COLS = {"bbox", "xmin", "xmax", "ymin", "ymax", "geometry_bbox"}


def _parquet_top_level_columns(input_data: Path) -> list[str]:
    pf = pq.ParquetFile(input_data)
    try:
        return pf.schema_arrow.names
    except Exception:
        return pf.schema.names


def _select_tiling_columns(
    input_data: Path,
    schema_names: Optional[List[str]],
    geo_json: Optional[dict] = None,
) -> tuple:
    geo_col = "geometry"
    is_point = False
    is_polygon = False
    if geo_json is None:
        geo_json = get_geoparquet_metadata(input_data)
    if geo_json:
        from app.services.duckdb_service import duckdb_service
        geo_col = duckdb_service.detect_geometry_column({"geom_col": geo_json.get("primary_column")})
        types = geo_json.get("columns", {}).get(geo_col, {}).get("geometry_types", [])
        if types and all("point" in str(t).lower() for t in types):
            is_point = True
        if types and all("Polygon" in str(t) for t in types):
            is_polygon = True

    select_cols = []
    try:
        parquet_names = _parquet_top_level_columns(input_data)
        names = [name for name in (schema_names or parquet_names) if name in parquet_names] or parquet_names
        if _GRIIDAI_FID in names:
            select_cols.append(_GRIIDAI_FID)
    except Exception as e:
        logger.warning(f"[tippecanoe] fid-only column selection failed: {e}")

    if geo_col not in select_cols:
        select_cols.append(geo_col)
    return geo_col, select_cols, is_point, is_polygon


def _tiling_crs_args(input_data: Path, geo_col: str, geo_json: Optional[dict] = None) -> list:
    if geo_json is None:
        geo_json = get_geoparquet_metadata(input_data)
    if geo_json:
        crs_raw = geo_json.get("columns", {}).get(geo_col, {}).get("crs")
        if crs_raw:
            src_crs = normalize_crs(crs_raw)
            if src_crs:
                return ["-s_srs", src_crs, "-t_srs", "EPSG:4326", "-makevalid"]
    return ["-a_srs", "EPSG:4326"]


def _monitor_tippecanoe_stderr(
    proc,
    offset: float,
    scale: float,
    timeout_seconds: int,
    cmd: list[str] | str,
) -> list:
    max_tippecanoe_pct = 0.0

    def _report(msg: str, pct: float) -> None:
        if sdk_runtime.context.is_initialized():
            sdk_runtime.context.report_progress(msg, percent=round(pct, 1))

    stderr_lines = []
    stderr_queue: Queue[str | None] = Queue()

    def _reader() -> None:
        try:
            if proc.stderr is not None:
                for stderr_line in proc.stderr:
                    stderr_queue.put(stderr_line)
        finally:
            stderr_queue.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    deadline = time.monotonic() + max(1, int(timeout_seconds))

    while True:
        if proc.poll() is not None and stderr_queue.empty():
            break
        if time.monotonic() > deadline:
            stderr_dump = "\n".join(stderr_lines[-50:])
            logger.error(f"[tippecanoe] TIMEOUT after {timeout_seconds}s\n{stderr_dump}")
            _terminate_process(proc)
            raise SubprocessExecutionError(
                phase="subprocess_tiling",
                cmd=cmd,
                exit_code=-9,
                stderr=stderr_dump,
                note=f"Tiling timed out after {timeout_seconds} seconds",
            )
        try:
            line = stderr_queue.get(timeout=0.5)
        except Empty:
            continue
        if line is None:
            if proc.poll() is not None:
                break
            continue

        stderr_lines.append(line.rstrip())
        s = line.strip()
        if not s:
            continue

        try:
            payload = json_loads(s)
        except Exception:
            payload = None

        if isinstance(payload, dict) and "progress" in payload:
            raw_pct = payload.get("progress")
            try:
                pct = max(0.0, min(float(raw_pct), 100.0))
            except (TypeError, ValueError):
                pct = None
            if pct is not None:
                # Tippecanoe progress is not monotonic; it can move backward when it
                # retries tiles at lower detail. UI progress should stay monotonic.
                max_tippecanoe_pct = max(max_tippecanoe_pct, pct)
                _report(
                    f"Creating map preview ({max_tippecanoe_pct:.1f}%)...",
                    offset + (max_tippecanoe_pct / 100.0) * scale,
                )
                continue

        if s.startswith("Read "):
            _report("Reading your dataset...", offset + scale * 0.02)
            continue
        if s.startswith("Merging "):
            _report("Organizing the map preview...", offset + scale * 0.05)
            continue
        if s.startswith("Reordering geometry"):
            _report("Arranging shapes for display...", offset + scale * 0.08)
            continue
        logger.info(f"[tippecanoe/ogr] {s}")

    return stderr_lines


def _terminate_process(proc) -> None:
    try:
        if proc.poll() is not None:
            return
        if hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if hasattr(os, "killpg"):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=5)
    except Exception as exc:
        logger.warning(f"[tippecanoe] failed to terminate timed-out process: {exc}")


def _read_pmtiles_header(path: Path) -> dict:
    try:
        out = run_checked_subprocess_capture(["pmtiles", "show", str(path), "--header-json"], phase="pmtiles_header")
        data = json_loads(out)
        raw_bounds = [data.get("MinLon"), data.get("MinLat"), data.get("MaxLon"), data.get("MaxLat")]
        has_valid_bounds = all(v is not None and isinstance(v, (int, float)) for v in raw_bounds)
        return {
            "min_zoom": data.get("MinZoom", 0),
            "max_zoom": data.get("MaxZoom", 14),
            "bounds_wgs84": raw_bounds if has_valid_bounds else None,
        }
    except Exception as e:
        logger.warning(f"[pmtiles --header-json] Failed: {e}")
        return {}


def _finalize_tippecanoe_result(input_data: Path, output_path: Path, layer_name: str) -> dict:
    bounds, center = None, None
    physical_meta = {}
    header = _read_pmtiles_header(output_path)
    actual_minzoom = header.get("min_zoom", 0)
    actual_maxzoom = header.get("max_zoom", 14)
    if header.get("bounds_wgs84"):
        bounds = header["bounds_wgs84"]
    try:
        inspect_res = run_checked_subprocess_capture(["pmtiles", "show", str(output_path), "--metadata"], phase="pmtiles_metadata")
        physical_meta = json_loads(inspect_res)
    except Exception as e:
        logger.warning(f"Tippecanoe: Failed to read pmtiles metadata JSON: {e}")

    if not bounds:
        try:
            if input_data.suffix.lower() == ".parquet":
                geo = get_geoparquet_metadata(input_data)
                if geo:
                    primary = geo.get("primary_column", "geometry")
                    bbox = geo.get("columns", {}).get(primary, {}).get("bbox")
                    crs_raw = geo.get("columns", {}).get(primary, {}).get("crs")
                    if bbox and len(bbox) in (4, 6):
                        b2d = [float(bbox[0]), float(bbox[1]), float(bbox[3 if len(bbox) == 6 else 2]), float(bbox[4 if len(bbox) == 6 else 3])]
                        crs_str = normalize_crs(crs_raw) if crs_raw else None
                        if crs_str and crs_str != "EPSG:4326":
                            bounds = reproject_bounds_to_wgs84(b2d, crs_str) or b2d
                        else:
                            bounds = b2d
            else:
                v_info = pyogrio.read_info(input_data)
                bounds = list(v_info.get("total_bounds")) if v_info.get("total_bounds") is not None else None
        except Exception:
            pass

    if bounds and len(bounds) == 4:
        if not header.get("bounds_wgs84") and (abs(bounds[1]) > 90 or abs(bounds[3]) > 90):
            logger.warning(f"Tiling fallback bounds out-of-range {bounds} — possibly bad CRS metadata. Discarding.")
            bounds = None
    if bounds and len(bounds) == 4:
        center = [float((bounds[0] + bounds[2]) / 2), float((bounds[1] + bounds[3]) / 2)]

    geometry_types = []
    try:
        tilestats = physical_meta.get("tilestats") or {}
        if isinstance(tilestats, str):
            tilestats = json_loads(tilestats)
        first_layer = (tilestats.get("layers") or [None])[0]
        if first_layer:
            g_type = first_layer.get("geometry")
            if g_type:
                geometry_types = [str(g_type)]
    except Exception:
        pass

    return {
        "file_format": "pmtiles",
        "layer_name": layer_name,
        "minzoom": actual_minzoom,
        "maxzoom": actual_maxzoom,
        "bounds_wgs84": bounds,
        "center": center,
        "geometry_types": geometry_types,
    }


def run_tippecanoe(
    input_data: Path,
    output_path: Path,
    layer_name: str,
    offset: float = 0,
    scale: float = 100,
    schema_names: Optional[List[str]] = None,
    feature_count: Optional[int] = None,
) -> dict:
    """Generate PMTiles from a GeoParquet file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    logger.info(f"[tippecanoe] START layer={layer_name} file={input_data.stat().st_size / 1e6:.0f}MB")

    geo_json = get_geoparquet_metadata(input_data)
    geo_col, select_cols, is_point, is_polygon = _select_tiling_columns(input_data, schema_names, geo_json=geo_json)
    crs_args = _tiling_crs_args(input_data, geo_col, geo_json=geo_json)

    if feature_count is None and input_data.suffix.lower() == ".parquet":
        try:
            feature_count = pq.ParquetFile(input_data).metadata.num_rows
        except Exception:
            pass

    max_zoom = 10 if is_polygon else 14

    tipp_cmd = [
        "tippecanoe", "-o", str(output_path), "-f", "-Z0", f"-z{max_zoom}",
        "-P",
        "--json-progress",
        "--progress-interval=1",
        "--no-feature-limit",
        "--no-tile-size-limit",
        "-l", layer_name, "--use-attribute-for-id=_mvt_id",
    ]
    if is_point:
        # Keep every point available at every generated zoom. Tippecanoe's
        # default drop-rate thins dense point layers at lower zooms.
        tipp_cmd.append("--drop-rate=1")

    if sdk_runtime.context.is_initialized():
        sdk_runtime.context.report_progress("Starting the map preview...", percent=offset)

    temp_geojson = None
    exec_cmd: list[str] | str = tipp_cmd
    try:
        if ogr_cli_parquet_available() and _GRIIDAI_FID in select_cols:
            select_clause = f'"{_GRIIDAI_FID}", "{_GRIIDAI_FID}" AS "_mvt_id"'
            ogr_cmd = [
                "ogr2ogr", "-f", "GeoJSONSeq", "/vsistdout/",
                str(input_data), "-sql", f'SELECT {select_clause} FROM "{input_data.stem}"',
            ] + crs_args
            pipeline = f"set -o pipefail && {shlex.join(ogr_cmd)} | {shlex.join(tipp_cmd)}"
            exec_cmd = pipeline
            proc = subprocess.Popen(["bash", "-lc", pipeline], stderr=subprocess.PIPE, text=True, start_new_session=True)
        else:
            temp_geojson = output_path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp.json")
            gdf = gpd.read_parquet(input_data, columns=select_cols)
            gdf["_mvt_id"] = gdf[_GRIIDAI_FID] if _GRIIDAI_FID in gdf.columns else range(len(gdf))
            gdf.to_file(temp_geojson, driver="GeoJSONSeq", index=False)
            del gdf
            exec_cmd = tipp_cmd + [str(temp_geojson)]
            proc = subprocess.Popen(exec_cmd, stderr=subprocess.PIPE, text=True, start_new_session=True)

        timeout_seconds = max(300, min(3600, int((feature_count or 1) * 2 + 300)))
        stderr_lines = _monitor_tippecanoe_stderr(proc, offset, scale, timeout_seconds, exec_cmd)
        proc.wait()
        if proc.returncode != 0:
            stderr_dump = "\n".join(stderr_lines[-50:])
            logger.error(f"[tippecanoe] FAILED code={proc.returncode}\n{stderr_dump}")
            raise SubprocessExecutionError(
                phase="subprocess_tiling",
                cmd=exec_cmd,
                exit_code=proc.returncode,
                stderr=stderr_dump,
                note=f"Tiling failed with code {proc.returncode}",
            )
        logger.info(f"[tippecanoe] DONE layer='{layer_name}' {output_path.stat().st_size / 1e6:.1f}MB")
        return _finalize_tippecanoe_result(input_data, output_path, layer_name)
    except Exception as e:
        logger.error(f"[tippecanoe] exception: {e}")
        raise
    finally:
        if temp_geojson and temp_geojson.exists():
            try:
                temp_geojson.unlink()
            except Exception:
                pass
