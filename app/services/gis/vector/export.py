"""Vector export helpers — convert GeoParquet to consumer formats via GDAL VectorTranslate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, List, Optional

from osgeo import gdal

from app.constants.assets import PRIMARY_FID
from app.constants.formats import FormatConfig
from app.core.logging import logger
from app.services.gis.gdal_progress import gdal_progress_bridge

gdal.UseExceptions()

_INTERNAL_COLUMNS = {"geometry_bbox", "__index_level_0__"}


def _resolve_footer_crs_overrides(source_path: Path) -> list[str]:
    """Return ordered CRS= override candidates derived from GeoParquet footer metadata.

    In our GDAL 3.12 GeoParquet export path, the Parquet driver can open a file whose
    footer contains valid CompoundCRS metadata but still return None from
    GetSpatialRef() on the source layer. We read the footer CRS directly and build
    progressively weaker CRS= candidates:
    1. full PROJJSON
    2. full WKT
    3. demoted 2D EPSG/WKT fallback

    This lets export preserve CompoundCRS semantics when GDAL/output format can
    handle them, while still retaining the old 2D fallback path when needed.
    """
    try:
        import pyarrow.parquet as pq
        from osgeo import osr

        raw_meta = pq.read_metadata(str(source_path)).metadata or {}
        geo_bytes = raw_meta.get(b"geo") or raw_meta.get(b"gdal:geo")
        if not geo_bytes:
            return []

        geo = json.loads(geo_bytes)
        geom_col = geo.get("primary_column", "geometry")
        crs_obj = geo.get("columns", {}).get(geom_col, {}).get("crs")
        if not crs_obj:
            return []

        srs = osr.SpatialReference()
        if srs.SetFromUserInput(json.dumps(crs_obj)) != 0:
            return []

        candidates: list[str] = []
        projjson = json.dumps(crs_obj)
        if projjson:
            candidates.append(projjson)

        try:
            compound_wkt = srs.ExportToWkt()
            if compound_wkt:
                candidates.append(compound_wkt)
        except Exception:
            pass

        srs_2d = srs.Clone()
        srs_2d.DemoteTo2D(None)

        auth_name = srs_2d.GetAuthorityName(None)
        auth_code = srs_2d.GetAuthorityCode(None)
        if auth_name and auth_code:
            fallback_epsg = f"{auth_name}:{auth_code}"
            logger.info(f"[export] Footer CRS fallback candidate: {fallback_epsg}")
            candidates.append(fallback_epsg)

        try:
            demoted_wkt = srs_2d.ExportToWkt()
            if demoted_wkt:
                candidates.append(demoted_wkt)
        except Exception:
            pass

        # Preserve order while de-duplicating large strings.
        deduped: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            if candidate and candidate not in seen:
                deduped.append(candidate)
                seen.add(candidate)
        return deduped
    except Exception as e:
        logger.warning(f"[export] Footer CRS override resolution failed: {e}")

    return []


def export_vector_to_format(
    source_path: Path,
    output_dir: Path,
    asset_name: str,
    format_config: FormatConfig,
    target_crs: Optional[str] = None,
    report_progress: Optional[Callable[[str, Optional[float]], None]] = None,
    progress_start: float = 0.0,
    progress_end: float = 0.0,
) -> List[Path]:
    """Convert a GeoParquet file to a consumer vector format using GDAL VectorTranslate.

    Returns a list of output files — one for GeoJSON/KML, multiple for Shapefile.
    The caller zips them when format_config.is_archive=True.
    """
    def _report(msg: str, pct: Optional[float] = None) -> None:
        if report_progress:
            report_progress(msg, pct)

    driver_name = format_config.gdal_driver
    export_internal_columns = set(_INTERNAL_COLUMNS)
    if driver_name == "ESRI Shapefile":
        # Keep the platform join key internal to avoid DBF's 10-char truncation
        # turning `griidai_fid` into a confusing external field.
        export_internal_columns.add(PRIMARY_FID)

    if driver_name == "ESRI Shapefile":
        # Shapefile driver writes multiple files into a directory
        shp_dir = output_dir / asset_name
        shp_dir.mkdir(parents=True, exist_ok=True)
        output_target = str(shp_dir)
    else:
        ext = format_config.export_extension
        output_target = str(output_dir / f"{asset_name}{ext}")

    conversion_message = f"Converting to {format_config.format_id.upper()}..."
    if progress_end > progress_start:
        _report(conversion_message, progress_start)
    else:
        _report(conversion_message, None)

    vt_options: dict = {"format": driver_name, "accessMode": "overwrite", "layerName": asset_name, "SQLDialect": "SQLITE"}
    if target_crs:
        vt_options["dstSRS"] = target_crs
        vt_options["reproject"] = True

    # Strip internal artifact columns before export. For Shapefile, also remove
    # the platform join key so DBF field-name limits do not expose a truncated
    # `griidai_fi` column in user-facing output.
    # selectFields doesn't filter GDAL's Arrow fast-path batch reader for Parquet —
    # we must use SQLStatement so the column filter happens before WriteArrowBatch.
    #
    # Some GDAL 3.12 GeoParquet inputs carry valid footer CRS metadata but still expose
    # no layer SpatialRef through the Parquet driver. Re-open with CRS= so the source
    # layer has a visible SRS for the KML guard and VectorTranslate reprojection path.
    # Try full CompoundCRS forms first, then fall back to 2D demotion only if needed.
    vt_source: str | object = str(source_path)  # passed to VectorTranslate as src
    probe_ds = gdal.OpenEx(str(source_path), gdal.OF_VECTOR)
    if probe_ds:
        probe_layer = probe_ds.GetLayer(0)
        if probe_layer and probe_layer.GetSpatialRef() is None:
            probe_ds = None  # close probe handle before re-opening
            for crs_override in _resolve_footer_crs_overrides(source_path):
                crs_ds = gdal.OpenEx(str(source_path), gdal.OF_VECTOR, open_options=[f"CRS={crs_override}"])
                if not crs_ds:
                    continue
                candidate_layer = crs_ds.GetLayer(0)
                candidate_srs = candidate_layer.GetSpatialRef() if candidate_layer else None
                if candidate_srs is None:
                    crs_ds = None
                    continue
                logger.info(
                    "[export] Re-opened GeoParquet with footer-derived CRS override "
                    f"(compound={bool(candidate_srs.IsCompound())})"
                )
                vt_source = crs_ds  # VectorTranslate reads from the open dataset
                probe_ds = crs_ds   # reuse for inspection below
                probe_layer = candidate_layer
                break

    if probe_ds:
        layer = probe_ds.GetLayer(0)
        if layer:
            layer_name = layer.GetName()
            defn = layer.GetLayerDefn()
            all_fields = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
            export_fields = [f for f in all_fields if f not in export_internal_columns]
            # SQLite dialect doesn't auto-include geometry in explicit SELECTs — must name it.
            # Always emit a SQLStatement so internal columns are excluded even if export_fields is empty.
            geom_col = layer.GetGeometryColumn() or "geometry"
            fields_csv = (", " + ", ".join(f'"{f}"' for f in export_fields)) if export_fields else ""
            vt_options["SQLStatement"] = f'SELECT "{geom_col}"{fields_csv} FROM "{layer_name}"'

            if driver_name == "ESRI Shapefile":
                truncated = [f for f in export_fields if len(f) > 10]
                if truncated:
                    logger.warning(
                        f"[export] Shapefile field name limit is 10 chars — "
                        f"the following fields will be silently truncated by GDAL: {truncated}"
                    )

            if driver_name == "KML":
                srs = layer.GetSpatialRef()
                if srs is None or (not srs.IsProjected() and not srs.IsGeographic()):
                    raise RuntimeError(
                        "KML export requires a known CRS but the source layer has no "
                        "parseable spatial reference. Reprojection to EPSG:4326 cannot proceed."
                    )
        probe_ds = None  # close inspection handle (VectorTranslate re-opens or uses vt_source)

    with gdal_progress_bridge(
        message=conversion_message,
        start_pct=progress_start,
        end_pct=progress_end,
        report_progress=report_progress,
    ) as progress_callback:
        vector_translate_options = gdal.VectorTranslateOptions(callback=progress_callback, **vt_options)
        result = gdal.VectorTranslate(output_target, vt_source, options=vector_translate_options)

    if result is None:
        raise RuntimeError(
            f"GDAL VectorTranslate failed for {format_config.format_id}: {gdal.GetLastErrorMsg()}"
        )

    result = None  # close/flush

    if driver_name == "ESRI Shapefile":
        output_files = list(shp_dir.iterdir())
        if not output_files:
            raise RuntimeError(f"Shapefile export produced no files in {shp_dir}")
        present_exts = {f.suffix.lower() for f in output_files}
        missing = [ext for ext in (".shx", ".dbf") if ext not in present_exts]
        if missing:
            raise RuntimeError(
                f"Shapefile export is missing required sidecar(s): {missing}. "
                f"Files present: {[f.name for f in output_files]}"
            )
    else:
        output_file = Path(output_target)
        if not output_file.exists():
            raise RuntimeError(f"Output file not created at {output_target}")
        output_files = [output_file]

    size_mb = sum(f.stat().st_size for f in output_files) / (1024 * 1024)
    _report(f"Converted ({size_mb:.1f} MB)", None)
    logger.info(f"[export] {source_path.name} → {[f.name for f in output_files]} ({size_mb:.1f} MB)")

    return output_files
