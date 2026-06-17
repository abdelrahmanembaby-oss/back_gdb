"""Helpers for publishing tool-generated vector artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from app.constants.assets import PRIMARY_FID
from app.core.execution.base import DataValidationError
from app.services.gis.vector.crs import validate_crs
from app.services.gis.vector.conversion import (
    convert_layer_to_geoparquet,
    is_geoparquet,
)
from app.services.gis.vector.metadata import (
    build_vector_viz_file_metadata,
    canonical_geoparquet_metadata,
    inspect_vector_source_state,
)
from app.services.gis.vector.models import PreparedVectorArtifact
from app.services.gis.vector.tiling import run_tippecanoe
from app.utils.file_handling import sanitize_filename


def _validate_geoparquet_primary_column(file_path: Path) -> None:
    """Reject GeoParquet files whose declared geometry column is missing from schema."""
    from app.services.gis.vector.conversion import get_geoparquet_metadata

    geo = get_geoparquet_metadata(file_path)
    if not geo:
        return

    primary_column = str(geo.get("primary_column") or "").strip()
    if not primary_column:
        return

    import pyarrow.parquet as pq

    schema_names = set(pq.ParquetFile(file_path).schema_arrow.names)
    if primary_column not in schema_names:
        raise DataValidationError(
            f"{file_path.name} has GeoParquet footer metadata that references missing geometry "
            f"column '{primary_column}'. Re-write it as plain tabular parquet or preserve the geometry column."
        )


def prepare_vector_artifact_for_publish(
    file_path: Path,
    *,
    artifact_name: Optional[str] = None,
    source_crs_override: Optional[str] = None,
    report_progress: Optional[Callable[[str, float], None]] = None,
    progress_start: float = 70.0,
    progress_end: float = 88.0,
) -> PreparedVectorArtifact:
    """Normalize a tool-produced vector output only when needed."""
    def _report(message: str, percent: float) -> None:
        if report_progress is not None:
            report_progress(message, round(percent, 1))

    display_name = artifact_name or file_path.stem
    layer_name = sanitize_filename(Path(display_name).stem).replace(" ", "_") or "layer_0"

    if not is_geoparquet(file_path):
        raise ValueError(f"{file_path.name} is not a vector parquet artifact")

    _validate_geoparquet_primary_column(file_path)

    normalized = False
    final_path = file_path
    # Pass None — layer_name (artifact display name) is not a source layer selector.
    # All supported formats are single-layer; inspection and conversion auto-detect.
    inspection = inspect_vector_source_state(file_path, layer_name=None, source_crs_override=source_crs_override)
    validate_crs(inspection.get("crs"), context=f"vector artifact '{display_name}'")
    needs_normalization = (
        not inspection.get("is_geoparquet")
        or not inspection.get("has_fid")
        or not inspection.get("crs")
    )

    if needs_normalization:
        _report("Preparing your dataset...", progress_start)
        final_path = file_path.with_suffix(".prepared.parquet")
        final_path = convert_layer_to_geoparquet(
            file_path,
            final_path,
            layer_name=None,
            source_crs_override=source_crs_override,
            report_progress=report_progress,
            progress_start=progress_start,
            progress_end=progress_end,
        )
        normalized = final_path != file_path
    else:
        _report("Checking your dataset...", progress_start)
        _report("Dataset ready to save.", progress_end)

    asset_metadata = canonical_geoparquet_metadata(final_path, layer_name=layer_name)
    feature_count = int(asset_metadata.get("feature_count") or 0)
    if feature_count == 0:
        raise DataValidationError(
            f"{display_name} contains 0 spatial features. Empty vector datasets cannot be optimized or tiled."
        )
    schema_names = [
        item.get("name")
        for item in (asset_metadata.get("schema") or [])
        if isinstance(item, dict) and item.get("name")
    ]
    has_fid = str(asset_metadata.get("join_field") or "").lower() == PRIMARY_FID.lower()

    return PreparedVectorArtifact(
        data_path=final_path,
        layer_name=layer_name,
        asset_metadata=asset_metadata,
        schema_names=schema_names,
        feature_count=feature_count,
        normalized=normalized,
        has_fid=has_fid,
    )


def generate_vector_viz_artifact(
    prepared: PreparedVectorArtifact,
    *,
    root_asset_id: str,
    output_dir: Optional[Path] = None,
    progress_offset: float = 92.0,
    progress_scale: float = 8.0,
) -> tuple[Path, dict]:
    """Generate PMTiles from a prepared GeoParquet artifact."""
    pmtiles_dir = output_dir or prepared.data_path.parent
    pmtiles_path = pmtiles_dir / f"{prepared.layer_name}.pmtiles"
    pm_meta = run_tippecanoe(
        prepared.data_path,
        pmtiles_path,
        prepared.layer_name,
        offset=progress_offset,
        scale=progress_scale,
        schema_names=prepared.schema_names,
        feature_count=prepared.feature_count,
    )
    file_metadata = build_vector_viz_file_metadata(root_asset_id, pm_meta)
    return pmtiles_path, file_metadata
