"""High-level raster preprocessing pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from app.sdk import runtime as sdk_runtime
from app.services.gis.raster.conversion import convert_to_cog
from app.services.gis.raster.metadata import split_raster_metadata
from app.services.gis.raster.models import RasterArtifact, RasterPreprocessResult


def preprocess_raster_asset(
    *,
    file_path: Path,
    optimized_dir: Path,
    root_asset_id: str,
    asset_name: Optional[str] = None,
    subdataset_name: Optional[str] = None,
    source_crs_override: Optional[str] = None,
    cleanup_source: bool = True,
    output_stem: Optional[str] = None,
    report_progress: Optional[Callable[[str, float], None]] = None,
) -> RasterPreprocessResult:
    """Convert a source raster into a canonical COG artifact."""
    report = report_progress or _default_report
    report("Preparing your image data...", 10)
    final_path, final_metadata = convert_to_cog(
        file_path,
        output_dir=optimized_dir,
        subdataset_name=subdataset_name,
        source_crs_override=source_crs_override,
        cleanup_source=cleanup_source,
        output_stem=output_stem,
    )
    asset_metadata, file_metadata = split_raster_metadata(final_metadata)

    artifact = {
        "path": str(final_path),
        "asset_id": root_asset_id,
        "name": asset_name,
        "file_format": "cog",
        "purpose": "data",
        "asset_metadata": asset_metadata,
        "file_metadata": file_metadata,
    }
    if subdataset_name:
        artifact["asset_metadata"]["source_subdataset_name"] = subdataset_name
        artifact["file_metadata"]["source_subdataset_name"] = subdataset_name
    return RasterPreprocessResult(
        artifact=RasterArtifact(optimized_path=final_path, asset_metadata=asset_metadata),
        artifacts=[artifact],
    )


def _default_report(message: str, percent: float) -> None:
    if sdk_runtime.context.is_initialized():
        sdk_runtime.context.report_progress(message, percent=percent)
