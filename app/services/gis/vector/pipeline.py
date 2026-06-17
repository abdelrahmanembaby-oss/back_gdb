"""High-level vector preprocessing pipeline."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable, Optional

from app.utils.file_handling import sanitize_filename, get_potential_sidecars

from app.core.logging import logger
from app.sdk import runtime as sdk_runtime
from app.core.execution.base import DataValidationError
from app.services.gis.vector.crs import validate_crs, normalize_crs
from app.services.gis.vector.conversion import convert_layer_to_geoparquet
from app.services.gis.vector.discovery import discover_vector_source
from app.services.gis.vector.metadata import (
    build_vector_asset_metadata,
    build_vector_viz_file_metadata,
)
from app.services.assets.semantics import ASSET_ROLE_STANDALONE
from app.services.gis.vector.models import VectorPreprocessResult
from app.services.gis.vector.tiling import run_tippecanoe


def preprocess_vector_asset(
    *,
    file_path: Path,
    optimized_dir: Path,
    root_asset_id: str,
    asset_name: str,
    asset_display_name: Optional[str] = None,
    source_crs_override: Optional[str] = None,
    pmtiles_dir: Optional[Path] = None,
    report_progress: Optional[Callable[[str, float], None]] = None,
) -> VectorPreprocessResult:
    """Convert a source vector dataset into canonical layer artifacts."""
    report = report_progress or _default_report
    discovery = discover_vector_source(file_path)
    spatial_layers = [layer for layer in discovery.layers if layer.is_spatial]

    # Fail fast if any vector layer discovery/read errors occurred.
    if discovery.errors:
        raise DataValidationError(
            f"Vector discovery failed for {file_path.name}: " + "; ".join(discovery.errors)
        )

    if not spatial_layers:
        raise DataValidationError(f"No spatial vector layers found in {file_path.name}")

    if len(spatial_layers) > 1:
        raise DataValidationError(
            f"{file_path.name} contains {len(spatial_layers)} layers. "
            "Multi-layer sources are not supported. Upload each layer as a separate file."
        )

    layer = spatial_layers[0]
    if not layer.crs and source_crs_override:
        layer.crs = normalize_crs(source_crs_override) or source_crs_override
    root_display_name = asset_display_name or asset_name
    display_name = Path(root_display_name).stem

    report("Preparing your dataset...", 10)

    validate_crs(layer.crs, context=f"vector layer '{display_name}'")
    _validate_wgs84_bounds(layer, display_name)

    safe_stem = sanitize_filename(display_name).replace(" ", "_") or "layer_0"
    out_path = optimized_dir / f"{safe_stem}.parquet"

    report(f"Preparing {display_name}...", 12)
    out_path = convert_layer_to_geoparquet(
        file_path,
        out_path,
        layer.layer_name,
        source_crs_override=source_crs_override,
        report_progress=report,
        progress_start=12,
        progress_end=20,
    )

    # If passthrough returned the original path, copy into optimized workspace.
    if out_path == file_path:
        canonical_out = optimized_dir / f"{safe_stem}.parquet"
        if canonical_out.resolve() != out_path.resolve():
            shutil.copy2(out_path, canonical_out)
        out_path = canonical_out
    elif file_path.exists() and file_path.resolve() != out_path.resolve():
        # Clean up source after successful conversion.
        try:
            if file_path.is_file():
                for sidecar_path in get_potential_sidecars(file_path):
                    if sidecar_path.exists():
                        sidecar_path.unlink()
                file_path.unlink()
            else:
                shutil.rmtree(file_path, ignore_errors=True)
        except Exception as exc:
            logger.warning(f"[preprocess_vector] cleanup failed for {file_path.name}: {exc}")

    report(f"Checking {display_name}...", 20)
    asset_metadata = build_vector_asset_metadata(out_path, layer_name=safe_stem)
    feature_count = asset_metadata.get("feature_count") or 0
    if feature_count == 0:
        raise DataValidationError(
            f"{display_name} contains 0 spatial features. Empty vector datasets cannot be optimized or tiled."
        )
    from app.utils.schema import normalize_schema_to_list
    schema_names = normalize_schema_to_list(asset_metadata.get("schema"))

    manifest_artifacts: list[dict[str, object]] = []
    manifest_artifacts.append({
        "path": str(out_path),
        "asset_id": root_asset_id,
        "name": display_name,
        "file_format": "geoparquet",
        "purpose": "data",
        "asset_metadata": asset_metadata,
        "asset_role": ASSET_ROLE_STANDALONE,
        "container_asset_id": None,
        "file_metadata": {},
    })

    if pmtiles_dir:
        report(f"Creating a map preview for {display_name}...", 22)
        pmtiles_path = pmtiles_dir / f"{safe_stem}.pmtiles"
        try:
            pm_meta = run_tippecanoe(
                out_path,
                pmtiles_path,
                safe_stem,
                offset=22,
                scale=73,
                schema_names=schema_names,
                feature_count=feature_count,
            )
            viz_file_metadata = build_vector_viz_file_metadata(root_asset_id, pm_meta)
            if pmtiles_path.exists():
                manifest_artifacts.append({
                    "path": str(pmtiles_path),
                    "asset_id": root_asset_id,
                    "file_format": "pmtiles",
                    "purpose": "viz",
                    "asset_role": ASSET_ROLE_STANDALONE,
                    "container_asset_id": None,
                    "file_metadata": viz_file_metadata,
                })
        except MemoryError:
            raise
        except Exception as viz_err:
            logger.error(
                "[preprocess_vector] PMTiles generation failed for '%s' (asset_id=%s); "
                "registering parquet without map preview. Error: %s",
                display_name,
                root_asset_id,
                viz_err,
                exc_info=True,
            )

    report("Saving your results...", 95)
    return VectorPreprocessResult(artifacts=manifest_artifacts)


def _validate_wgs84_bounds(layer, display_name: str) -> None:
    """Fail fast when geographic CRS bounds are impossible (swapped lat/lon or wrong CRS)."""
    if not layer.crs:
        return
    try:
        from pyproj import CRS as ProjCRS
        crs_obj = ProjCRS.from_user_input(layer.crs)
        if not crs_obj.is_geographic:
            return
    except Exception:
        return
    raw = layer.bounds or layer.bounds_wgs84
    if not raw or len(raw) < 4:
        return
    south, north = raw[1], raw[3]
    if abs(south) > 90 or abs(north) > 90:
        raise DataValidationError(
            f"Invalid coordinates in '{display_name}': latitude {south:.4f}–{north:.4f} is outside ±90. "
            "The file has swapped lat/lon in one or more features. Fix the source data before uploading."
        )


def _default_report(message: str, percent: float) -> None:
    if sdk_runtime.context.is_initialized():
        sdk_runtime.context.report_progress(message, percent=percent)
