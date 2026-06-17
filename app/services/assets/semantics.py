"""Authoritative asset and asset-file metadata semantics."""

from __future__ import annotations

from typing import Any, Dict, Optional, List, Union

from pydantic import BaseModel, ConfigDict, Field
from app.core.logging import logger


from app.utils.schema import normalize_schema_to_list


ASSET_ROLE_STANDALONE = "standalone"
ASSET_ROLE_CONTAINER = "container"
ASSET_ROLE_CONTAINER_CHILD = "container_child"


class AssetMetadataModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    layer_name: Optional[str] = None
    crs: Optional[str] = None
    bounds_wgs84: Optional[list[float]] = None
    geometry_types: Optional[list[str]] = None
    feature_count: Optional[int] = None
    join_field: Optional[str] = None
    schema_: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Field(default=None, alias="schema")
    layer_count: Optional[int] = None
    layers: Optional[list[Dict[str, Any]]] = None
    bands: Optional[list[Dict[str, Any]]] = None
    raster_facts: Optional[Dict[str, Any]] = None
    visuals: Optional[Dict[str, Any]] = None


class AssetFileMetadataModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    source_filename: Optional[str] = None
    layer_count: Optional[int] = None
    layer_name: Optional[str] = None
    minzoom: Optional[int] = None
    maxzoom: Optional[int] = None
    center: Optional[list[float]] = None
    bounds_wgs84: Optional[list[float]] = None
    geometry_types: Optional[list[str]] = None
    bands: Optional[list[Dict[str, Any]]] = None
    file_facts: Optional[Dict[str, Any]] = None


def _sanitize_metadata_bounds(raw: dict) -> None:
    """In-place removal of malformed or null spatial bounding boxes."""
    for key in ("bounds_wgs84", "center"):
        val = raw.get(key)
        if val is None:
            continue
        if not isinstance(val, (list, tuple)):
            raw.pop(key)
            continue
        
        # If any element is None, NaN, or Inf, the whole list is invalid for Pydantic list[float]
        import math
        invalid = False
        for x in val:
            if x is None:
                invalid = True
                break
            try:
                fx = float(x)
                if math.isnan(fx) or math.isinf(fx):
                    invalid = True
                    break
            except (TypeError, ValueError):
                invalid = True
                break
        
        if invalid:
            raw.pop(key)

def normalize_asset_metadata(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate and normalize Asset.metadata_ without losing unknown keys."""
    raw = dict(metadata or {})
    raw.pop("bounds", None)
    raw.pop("name", None)
    raw.pop("kind", None)
    raw.pop("src_geom_col", None)
    raw.pop("columns", None)
    raw.pop("format", None)
    
    _sanitize_metadata_bounds(raw)
    
    model = AssetMetadataModel.model_validate(raw)
    
    # 🚀 SAFETY GUARD: model_dump() only returns fields defined in the class.
    # We must manually merge back any 'extra' keys that the caller provided.
    clean = model.model_dump(exclude_none=True, by_alias=True)
    unknown = {k: v for k, v in raw.items() if k not in AssetMetadataModel.model_fields}
    if unknown:
        logger.debug(f"AssetMetadata: unknown keys preserved: {sorted(unknown)}")
        return {**unknown, **clean}
    return clean


def normalize_file_metadata(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate and normalize AssetFile.metadata_ without losing unknown keys."""
    raw = dict(metadata or {})
    raw.pop("bounds", None)
    
    _sanitize_metadata_bounds(raw)
    
    model = AssetFileMetadataModel.model_validate(raw)
    unknown = set(raw) - set(AssetFileMetadataModel.model_fields)
    if unknown:
        logger.debug(f"AssetFileMetadata: unknown keys preserved: {sorted(unknown)}")
    return model.model_dump(exclude_none=True, by_alias=True)


def build_original_file_metadata(
    *,
    file_format: str,
    filename: str,
    layer_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Metadata schema for `AssetFile(purpose='original')`."""
    return {
        "source_filename": filename,
        "layer_count": layer_count,
    }
