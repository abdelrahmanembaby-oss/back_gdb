"""Raster conversion helpers."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional, Tuple

from osgeo import gdal
from rio_cogeo.cogeo import cog_validate

from app.core.execution.base import DataValidationError
from app.core.logging import logger
from app.sdk import runtime as sdk_runtime
from app.services.gis.gdal_progress import gdal_progress_bridge
from app.services.gis.raster.metadata import (
    extract_raster_metadata,
    inspect_raster_source_state,
    resolve_raster_prj_crs,
)
from app.services.gis.raster.resampling import (
    INT_DTYPE_VALUES,
    get_gtiff_predictor_option,
    is_discrete_raster_dataset,
)

gdal.UseExceptions()


def is_cog(file_path: Path | str) -> Tuple[bool, list[str], list[str]]:
    """Check if a file is a valid Cloud Optimized GeoTIFF."""
    path_str = str(file_path)
    try:
        is_valid, errors, warnings = cog_validate(path_str, strict=True)
        return is_valid, errors, warnings
    except Exception as e:
        return False, [str(e)], []


def convert_to_cog(
    file_path: Path,
    output_dir: Optional[Path] = None,
    is_discrete: Optional[bool] = None,
    subdataset_name: Optional[str] = None,
    source_crs_override: Optional[str] = None,
    cleanup_source: bool = True,
    output_stem: Optional[str] = None,
) -> Tuple[Path, dict]:
    """Convert a raster to a Cloud-Optimized GeoTIFF and return (path, metadata).

    Args:
        file_path: Source raster path or container path.
        output_dir: Optional output directory (defaults to alongside source).
        is_discrete: When True, uses NEAREST overview resampling to preserve
            integer class IDs in discrete classification maps. If None (default),
            auto-detects based on color table and data type.
        subdataset_name: Specific subdataset connection string (e.g. for GDB/GPKG rasters).
        source_crs_override: Optional CRS to assign/use when the source file does not provide one.
        cleanup_source: Delete the source after conversion when it is a throwaway local file.
        output_stem: Optional safe stem for the output COG filename.
    """
    input_source = subdataset_name if subdataset_name else str(file_path)

    if not subdataset_name and not file_path.exists():
        raise FileNotFoundError(f"Source file not found: {file_path}")

    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_output_stem = Path(str(output_stem)).stem.strip() if output_stem else ""
        # If it's a subdataset, use the subdataset name for the output file
        if safe_output_stem:
            target_path = output_dir / f"{safe_output_stem}.tif"
        elif subdataset_name:
            # "OpenFileGDB:path.gdb:raster_name" -> "raster_name.tif"
            simple_name = subdataset_name.split(":")[-1]
            target_path = output_dir / f"{simple_name}.tif"
        else:
            target_path = output_dir / f"{file_path.stem}.tif"
            if target_path.resolve() == file_path.resolve():
                target_path = output_dir / f"{file_path.stem}_cog.tif"
    else:
        target_path = file_path.with_suffix(file_path.suffix + ".tmp_cog")

    if output_dir and target_path.exists():
        return target_path, extract_raster_metadata(target_path, compute_stats=True, approx_stats=True)

    prj_crs = None
    prj_error = None
    if not source_crs_override and not subdataset_name:
        try:
            prj_crs = resolve_raster_prj_crs(file_path)
        except Exception as e:
            prj_error = str(e)

    inspection = inspect_raster_source_state(
        input_source,
        source_crs_override=source_crs_override,
        fallback_resolved_crs=prj_crs,
        fallback_crs_error=prj_error,
        check_cog_validity=False,
    )
    resolved_crs = inspection.get("resolved_crs")
    effective_crs_override = source_crs_override or prj_crs

    src_ds = gdal.Open(input_source)
    if src_ds is None:
        raise RuntimeError(f"Failed to open source with GDAL: {input_source}")

    src_projection = src_ds.GetProjection()
    if not src_projection and not resolved_crs:
        if prj_error:
            raise DataValidationError(
                f"This file includes an invalid .prj sidecar and its CRS could not be determined: {prj_error}"
            )
        raise DataValidationError(
            "This file has no coordinate reference system (CRS). "
            "Assign a CRS before continuing."
        )

    result_ds = None
    try:
        band = src_ds.GetRasterBand(1)
        if band is None:
            raise DataValidationError("Raster has no bands — the file may be corrupt or incomplete.")
        dtype = band.DataType

        # Auto-detect discrete rasters: preserve category IDs during overview generation.
        if is_discrete is None:
            is_discrete = is_discrete_raster_dataset(src_ds)

        ov_resampling = "NEAREST" if is_discrete else "AVERAGE"

        predictor = get_gtiff_predictor_option(band)
        # Fix incompatible nodata: if the stored nodata value overflows the dtype
        # (e.g. -9999 in an int8 file), clear the nodata tag in-place before translation.
        # Do not guess a replacement sentinel like 0; it can collide with real data.
        _dtype_nodata_ranges = {
            gdal.GDT_Byte:   (0, 255),
            gdal.GDT_Int16:  (-32768, 32767),
            gdal.GDT_UInt16: (0, 65535),
            gdal.GDT_Int32:  (-2147483648, 2147483647),
            gdal.GDT_UInt32: (0, 4294967295),
        }
        gdt_int8 = getattr(gdal, "GDT_Int8", None)
        if gdt_int8 in INT_DTYPE_VALUES:
            _dtype_nodata_ranges[gdt_int8] = (-128, 127)
        raw_nodata = band.GetNoDataValue()
        if raw_nodata is not None and dtype in _dtype_nodata_ranges:
            lo, hi = _dtype_nodata_ranges[dtype]
            if not (lo <= raw_nodata <= hi):
                # Safe to reset: the nodata value physically cannot exist as a pixel
                # value in this dtype (e.g. -9999 in int8). Clearing the nodata tag
                # preserves pixels and avoids inventing a bad sentinel.
                band.DeleteNoDataValue()
                logger.warning(
                    f"Auto-fix: nodata={raw_nodata} out of range for dtype={gdal.GetDataTypeName(dtype)}"
                    f" in '{file_path.name}', cleared nodata tag."
                )

        import shutil
        _disk = shutil.disk_usage(str(target_path.parent))
        logger.info(
            "COG pre-convert disk | path=%s | free_gb=%.1f | total_gb=%.1f",
            target_path.parent, _disk.free / 1e9, _disk.total / 1e9,
        )

        with gdal_progress_bridge(
            message="Preparing your results...",
            start_pct=10.0,
            end_pct=90.0,
            report_progress=(
                lambda msg, pct: sdk_runtime.context.report_progress(msg, percent=pct)
                if sdk_runtime.context.is_initialized()
                else None
            ),
        ) as progress_callback:
            translate_options = gdal.TranslateOptions(
                format="COG",
                creationOptions=[
                    "COMPRESS=ZSTD", "LEVEL=3", predictor,
                    f"OVERVIEW_RESAMPLING={ov_resampling}", "BIGTIFF=YES",
                    "NUM_THREADS=ALL_CPUS", "BLOCKSIZE=512", "SPARSE_OK=TRUE",
                ],
                outputSRS=effective_crs_override or resolved_crs or None,
                callback=progress_callback,
            )
            result_ds = gdal.Translate(str(target_path), src_ds, options=translate_options)
            if not result_ds:
                raise RuntimeError(f"GDAL Translate returned None for {input_source}")

        del src_ds
        src_ds = None
        result_ds.FlushCache()
        del result_ds
        result_ds = None

        # Only cleanup throwaway upload copies. Container sources such as FileGDB
        # directories can be needed by sibling children after one raster converts.
        if cleanup_source and not subdataset_name:
            logger.info(f"Proactive Cleanup: Source {file_path.name} no longer needed after COG conversion.")
            try:
                if file_path.exists():
                    if file_path.is_file():
                        file_path.unlink()
                    elif file_path.is_dir():
                        shutil.rmtree(file_path, ignore_errors=True)
            except Exception as e:
                logger.warning(f"Cleanup failed for {file_path.name}: {e}")

        final_metadata = extract_raster_metadata(target_path, compute_stats=True, approx_stats=True)
        return target_path, final_metadata
    finally:
        if src_ds is not None:
            del src_ds
        if result_ds is not None:
            del result_ds
