"""Centralized Metadata Service - Unified entry point for all geospatial and tabular metadata."""

import os
from pathlib import Path
from typing import Dict, Any, Optional

from app.core.logging import logger
from app.constants.assets import AssetKind
from app.utils.file_handling import format_file_size
from app.services.gis.raster import extract_raster_metadata
from app.services.gis.vector.metadata import extract_vector_metadata
from app.services.gis.tabular.metadata import extract_tabular_metadata


def extract_metadata(file_path: Path | str, kind: Optional[AssetKind] = None, size_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Unified entry point for metadata extraction across raster, vector, and tabular types.

    Args:
        size_bytes: Known file size; forwarded to raster extraction so cloud
                    paths (which can't stat) still report a correct value.
    """
    file_str = str(file_path)
    is_cloud = file_str.startswith(("gs://", "gcss://"))

    if is_cloud:
        # Normalize cloud protocols to GDAL's /vsigs/ prefix
        target_path = file_str.replace("gcss://", "gs://").replace("gs://", "/vsigs/")
    else:
        target_path = Path(file_path)
        if not target_path.exists():
            return {"error": f"File not found: {file_path}"}

    if kind is None:
        from app.utils.file_handling import infer_asset_kind
        kind = infer_asset_kind([getattr(target_path, 'name', file_str)])

    try:
        if kind == AssetKind.RASTER:
            return extract_raster_metadata(
                target_path,
                size_bytes=size_bytes,
                compute_stats=True,
                approx_stats=True,
            )
        elif kind == AssetKind.VECTOR:
            return extract_vector_metadata(target_path)
        elif kind == AssetKind.TABULAR:
            return extract_tabular_metadata(target_path)
        else:
            # kind is OTHER/unknown — dispatch by extension so content probing still happens.
            # .parquet always goes through extract_vector_metadata: it reads only the Parquet
            # footer (O(1)) and returns geometry_types/bounds_wgs84 for GeoParquet, or empty
            # lists for plain parquet. _reconcile_kind correctly handles both outcomes.
            if file_str.endswith(".parquet"):
                return extract_vector_metadata(target_path)

            filename = getattr(target_path, 'name', file_str)
            size = 0 if is_cloud else (os.path.getsize(target_path) if not Path(target_path).is_dir() else 0)
            return {
                "filename": filename,
                "size_bytes": size_bytes or size,
                "size_str": format_file_size(size_bytes or size),
            }
    except Exception as e:
        logger.error(f"Metadata extraction failed: {e}", exc_info=True)
        return {"error": str(e)}
