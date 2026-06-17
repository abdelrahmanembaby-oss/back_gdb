"""Raster export helpers — convert COG files to consumer formats via GDAL."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional

from osgeo import gdal

from app.constants.formats import FormatConfig
from app.core.logging import logger
from app.services.gis.gdal_progress import gdal_progress_bridge
from app.services.gis.raster.resampling import (
    get_standard_gtiff_creation_options,
    is_discrete_raster_dataset,
)

gdal.UseExceptions()


def export_raster_to_format(
    cog_path: Path,
    output_path: Path,
    format_config: FormatConfig,
    target_crs: Optional[str] = None,
    report_progress: Optional[Callable[[str, Optional[float]], None]] = None,
    progress_start: float = 0.0,
    progress_end: float = 0.0,
) -> List[Path]:
    """Convert a COG raster to a consumer format using GDAL.

    Returns a list of output files — one file for most formats, two for PNG
    (image + .pgw world file). The caller zips them when format_config.is_archive=True.
    """
    def _report(msg: str, pct: Optional[float] = None) -> None:
        if report_progress:
            report_progress(msg, pct)

    def _segment(index: int, total: int) -> tuple[float, float]:
        if progress_end <= progress_start or total <= 0:
            return progress_start, progress_end
        width = (progress_end - progress_start) / total
        start = progress_start + (index * width)
        end = progress_start + ((index + 1) * width)
        return round(start, 1), round(end, 1)

    _report("Opening source raster...", None)
    src_ds = gdal.Open(str(cog_path), gdal.GA_ReadOnly)
    if src_ds is None:
        raise RuntimeError(f"GDAL could not open source file: {cog_path}")

    band_count = src_ds.RasterCount
    first_band = src_ds.GetRasterBand(1) if band_count >= 1 else None
    src_dtype = first_band.DataType if first_band else gdal.GDT_Byte
    driver_name = format_config.gdal_driver
    creation_options: list[str] = []
    band_list: Optional[list[int]] = None
    needs_byte_scale = False
    needs_rgb_expand = False
    rgb_expand_mode: Optional[str] = None
    bands_path: Optional[Path] = None
    resample_alg = gdal.GRA_Bilinear

    is_discrete = is_discrete_raster_dataset(src_ds)
    is_paletted = bool(
        first_band
        and (
            first_band.GetColorInterpretation() == gdal.GCI_PaletteIndex
            or first_band.GetColorTable() is not None
        )
    )
    if is_discrete:
        # Preserve class values when reprojecting categorical rasters.
        resample_alg = gdal.GRA_NearestNeighbour

    if driver_name == "JPEG":
        creation_options = ["QUALITY=90", "WORLDFILE=YES"]
        if is_paletted:
            needs_rgb_expand = True
            rgb_expand_mode = "rgb"
        else:
            band_list = [1, 2, 3] if band_count >= 3 else [1]
            # JPEG only supports 8-bit; scale only when source isn't already Byte
            # to avoid contrast-stretching faithful Byte rasters into 0-255.
            needs_byte_scale = src_dtype != gdal.GDT_Byte

    elif driver_name == "PNG":
        creation_options = ["ZLEVEL=6", "WORLDFILE=YES"]
        if not is_paletted:
            # PNG supports 1 (gray), 2 (gray+alpha), 3 (RGB), 4 (RGBA).
            # Preserve alpha when present; clamp to first 4 if more bands exist.
            if band_count >= 4:
                band_list = [1, 2, 3, 4]
            elif band_count == 3:
                band_list = [1, 2, 3]
            elif band_count == 2:
                band_list = [1, 2]
            else:
                band_list = [1]
            # PNG natively writes Byte and UInt16; everything else must be 8-bit.
            needs_byte_scale = src_dtype not in (gdal.GDT_Byte, gdal.GDT_UInt16)

    elif driver_name == "GTiff":
        creation_options = get_standard_gtiff_creation_options(first_band)

    try:
        total_steps = 1 + int(bool(target_crs and (needs_rgb_expand or band_list)))
        step_index = 0

        if target_crs:
            # gdal.Warp doesn't support bandList/scaleParams — pre-process to a temp GTiff first.
            if needs_rgb_expand:
                msg = f"Expanding palette for {format_config.format_id.upper()}..."
                seg_start, seg_end = _segment(step_index, total_steps)
                _report(msg, seg_start if progress_end > progress_start else None)
                bands_path = output_path.parent / f"_bands_{output_path.stem}.tif"
                with gdal_progress_bridge(
                    message=msg,
                    start_pct=seg_start,
                    end_pct=seg_end,
                    report_progress=report_progress,
                ) as progress_callback:
                    translate_options = gdal.TranslateOptions(
                        format="GTiff",
                        rgbExpand=rgb_expand_mode or "rgb",
                        callback=progress_callback,
                    )
                    src_ds = gdal.Translate(str(bands_path), src_ds, options=translate_options)
                    if src_ds is None:
                        raise RuntimeError(f"Palette expansion failed: {gdal.GetLastErrorMsg()}")
                cog_path.unlink(missing_ok=True)
                step_index += 1
            elif band_list:
                msg = f"Preparing bands for {format_config.format_id.upper()}..."
                seg_start, seg_end = _segment(step_index, total_steps)
                _report(msg, seg_start if progress_end > progress_start else None)
                bands_path = output_path.parent / f"_bands_{output_path.stem}.tif"
                with gdal_progress_bridge(
                    message=msg,
                    start_pct=seg_start,
                    end_pct=seg_end,
                    report_progress=report_progress,
                ) as progress_callback:
                    translate_kwargs = {
                        "format": "GTiff",
                        "bandList": band_list,
                        "callback": progress_callback,
                    }
                    if needs_byte_scale:
                        translate_kwargs["outputType"] = gdal.GDT_Byte
                        translate_kwargs["scaleParams"] = [[]]
                    translate_options = gdal.TranslateOptions(**translate_kwargs)
                    src_ds = gdal.Translate(str(bands_path), src_ds, options=translate_options)
                    if src_ds is None:
                        raise RuntimeError(f"Band preparation failed: {gdal.GetLastErrorMsg()}")
                cog_path.unlink(missing_ok=True)
                step_index += 1

            msg = f"Reprojecting to {target_crs} and converting to {format_config.format_id.upper()}..."
            seg_start, seg_end = _segment(step_index, total_steps)
            _report(msg, seg_start if progress_end > progress_start else None)
            with gdal_progress_bridge(
                message=msg,
                start_pct=seg_start,
                end_pct=seg_end,
                report_progress=report_progress,
            ) as progress_callback:
                warp_options = gdal.WarpOptions(
                    dstSRS=target_crs,
                    format=driver_name,
                    creationOptions=creation_options or None,
                    resampleAlg=resample_alg,
                    callback=progress_callback,
                )
                out_ds = gdal.Warp(str(output_path), src_ds, options=warp_options)
                if out_ds is None:
                    raise RuntimeError(
                        f"GDAL Warp failed (target_crs={target_crs}): {gdal.GetLastErrorMsg()}"
                    )
            out_ds.FlushCache()
            out_ds = None
            src_ds = None
            if not bands_path:
                cog_path.unlink(missing_ok=True)

        else:
            msg = f"Converting to {format_config.format_id.upper()}..."
            seg_start, seg_end = _segment(step_index, total_steps)
            _report(msg, seg_start if progress_end > progress_start else None)
            with gdal_progress_bridge(
                message=msg,
                start_pct=seg_start,
                end_pct=seg_end,
                report_progress=report_progress,
            ) as progress_callback:
                translate_kwargs: dict = {
                    "format": driver_name,
                    "creationOptions": creation_options or None,
                    "callback": progress_callback,
                }
                if needs_rgb_expand:
                    translate_kwargs["rgbExpand"] = rgb_expand_mode or "rgb"
                elif band_list:
                    translate_kwargs["bandList"] = band_list
                    if needs_byte_scale:
                        translate_kwargs["outputType"] = gdal.GDT_Byte
                        translate_kwargs["scaleParams"] = [[]]

                translate_options = gdal.TranslateOptions(**translate_kwargs)
                out_ds = gdal.Translate(str(output_path), src_ds, options=translate_options)
                if out_ds is None:
                    raise RuntimeError(
                        f"GDAL Translate failed for {format_config.format_id}: {gdal.GetLastErrorMsg()}"
                    )
            out_ds.FlushCache()
            out_ds = None
            src_ds = None

    finally:
        if bands_path:
            bands_path.unlink(missing_ok=True)

    if not output_path.exists():
        raise RuntimeError(f"Output file not created at {output_path}")

    # GDAL does not auto-copy statistics to the output PAM (.aux.xml). Without them
    # QGIS renders PNG/JPEG against 0-255 — narrow-range data appears invisible.
    # approx_ok=True uses overviews so this is fast even on large files.
    if driver_name in ("PNG", "JPEG"):
        stat_ds = gdal.Open(str(output_path), gdal.GA_ReadOnly)
        if stat_ds is not None:
            for i in range(1, stat_ds.RasterCount + 1):
                stat_ds.GetRasterBand(i).ComputeStatistics(True)
            stat_ds.FlushCache()
            stat_ds = None

    output_files = [output_path]

    # Collect required sidecar (world file for PNG/JPEG) — driven by the format registry.
    if format_config.required_one_of_extensions:
        found = False
        for ext in format_config.required_one_of_extensions:
            sidecar = output_path.with_suffix(ext)
            if sidecar.exists():
                output_files.append(sidecar)
                found = True
                break
        if not found:
            raise RuntimeError(
                f"GDAL wrote no required sidecar alongside {output_path.name} "
                f"(expected one of {format_config.required_one_of_extensions}). "
                f"Export would lack spatial reference."
            )

    # Collect compound sidecars (e.g. .aux.xml) — driven by the format registry.
    for ext in format_config.compound_extensions:
        sidecar = output_path.with_name(output_path.name + ext)
        if sidecar.exists():
            output_files.append(sidecar)

    size_mb = sum(f.stat().st_size for f in output_files) / (1024 * 1024)
    _report(f"Converted ({size_mb:.1f} MB)", None)
    logger.info(f"[export] {cog_path.name} → {[f.name for f in output_files]} ({size_mb:.1f} MB)")

    return output_files
