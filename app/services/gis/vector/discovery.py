"""Source discovery for uploaded vector datasets."""

from __future__ import annotations

from pathlib import Path

from app.services.gis.vector.metadata import inspect_vector_source_state
from app.services.gis.vector.models import VectorDiscoveryResult, VectorLayerSourceInfo
from app.services.gis.vector.source_info import list_vector_layer_names


def _check_flatgeobuf_version(file_path: Path | str) -> int | None:
    """Return the FlatGeobuf version byte, or None if not a valid FlatGeobuf file.

    Uses GDAL VSI to support both local paths and cloud paths (/vsigs/, /vsiaz/, etc.).
    """
    try:
        from osgeo import gdal
        vsi_file = gdal.VSIFOpenL(str(file_path), "rb")
        if vsi_file is None:
            return None
        try:
            header = gdal.VSIFReadL(1, 4, vsi_file)
        finally:
            gdal.VSIFCloseL(vsi_file)
        if len(header) == 4 and header[:3] == b"fgb":
            return header[3]
    except Exception:
        pass
    return None


def discover_vector_source(file_path: Path) -> VectorDiscoveryResult:
    """Inspect a vector source and return layer-level discovery metadata."""
    path_str = str(file_path)
    clean_path = path_str.rstrip("/")
    suffix = Path(clean_path).suffix.lower()
    errors: list[str] = []

    if suffix in (".fgb", ".flatgeobuf"):
        fgb_version = _check_flatgeobuf_version(file_path)
        if fgb_version is not None and fgb_version != 3:
            return VectorDiscoveryResult(
                source_name=file_path.name,
                driver="FlatGeobuf",
                layers=[],
                errors=[
                    f"unsupported_flatgeobuf_version: This file uses FlatGeobuf version {fgb_version} "
                    f"which is not supported (only version 3 is). "
                    f"Please re-export as FlatGeobuf v3, GeoPackage (.gpkg), or GeoJSON."
                ],
            )

    if suffix == ".parquet":
        meta = inspect_vector_source_state(file_path, layer_name=file_path.stem)
        layer = VectorLayerSourceInfo(
            layer_name=meta.get("layer_name") or file_path.stem,
            geometry_types=meta.get("geometry_types", []),
            crs=meta.get("crs"),
            feature_count=meta.get("feature_count"),
            bounds=None,
            bounds_wgs84=meta.get("bounds_wgs84"),
            schema=meta.get("schema", {}),
            is_spatial=True,
        )
        return VectorDiscoveryResult(
            source_name=file_path.name,
            driver="GeoParquet",
            layers=[layer],
            errors=errors,
        )

    # 1. Discover Vector Layers
    layers = []
    driver = "Unknown"
    try:
        layer_names = list_vector_layer_names(file_path)
    except Exception as e:
        from app.core.logging import logger
        logger.warning(f"Failed to list vector layers for {file_path}: {e}")
        errors.append(f"list_vector_layers_failed: {str(e)}")
        layer_names = []
    
    for layer_name in layer_names:
        try:
            info = inspect_vector_source_state(file_path, layer_name)
            driver = info.get("driver", driver)
            layers.append(
                VectorLayerSourceInfo(
                    layer_name=info["layer_name"],
                    geometry_types=info.get("geometry_types", []),
                    crs=info.get("crs"),
                    feature_count=info.get("feature_count"),
                    bounds=info.get("bounds"),
                    bounds_wgs84=info.get("bounds_wgs84"),
                    schema=info.get("schema", {}),
                    is_spatial=bool(info.get("geometry_types")),
                )
            )
        except Exception:
            # Skip layers that fail to read (e.g. non-spatial tables in some drivers)
            errors.append(f"read_vector_layer_failed: {layer_name}")
            continue

    return VectorDiscoveryResult(
        source_name=file_path.name,
        driver=driver,
        layers=layers,
        errors=errors,
    )
