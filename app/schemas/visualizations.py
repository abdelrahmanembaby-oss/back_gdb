from typing import List, Optional, Dict, Any
from uuid import UUID
from pydantic import BaseModel, Field


class COGResponse(BaseModel):
    """Response schema for Cloud Optimized GeoTIFF conversion requests."""

    is_processing: bool = Field(
        ...,
        description="True if the COG is being created in the background, False if it's ready",
    )
    asset_name: Optional[str] = Field(None, description="Display name of the asset")
    task_id: Optional[UUID] = Field(
        None,
        description="Internal task ID",
    )
    file_path: Optional[str] = Field(
        None,
        description="Path to the COG file if available, otherwise None",
    )
    min: Optional[float] = Field(
        None,
        description="Minimum pixel value of the raster",
    )
    max: Optional[float] = Field(
        None,
        description="Maximum pixel value of the raster",
    )


class TileAccessResponse(BaseModel):
    """Response schema for tile access tokens."""

    token: str = Field(..., description="Tile access API key")
    url: Optional[str] = Field(None, description="The base URL for tile access (e.g. separate Cloud Run service)")
    expires_at: Optional[str] = Field(None, description="Optional token expiration time")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Metadata for the tileset (bounds, zooms, etc.)")
    render_contract: Optional[Dict[str, Any]] = Field(
        None,
        description="Canonical raster render contract for TiTiler and frontend rendering",
    )
    titiler_params: Optional[str] = Field(
        None,
        description="Pre-built TiTiler query string params (e.g. bidx, colormap_name)",
    )
    stats_url: Optional[str] = Field(
        None,
        description="Base TiTiler URL for /statistics (tile URL without /tiles/{TileMatrixSet} suffix)",
    )
    # Lineage flags (top-level columns on assets)
    asset_role: Optional[str] = Field(None, description="Asset role (standalone)")
    root_asset_id: Optional[UUID] = Field(None, description="Root asset ID for derived or container lineage")
    parent_asset_id: Optional[UUID] = Field(None, description="Parent asset ID for derived lineage")
    container_asset_id: Optional[UUID] = Field(None, description="Container asset ID for layer children")


class MapConfigResponse(BaseModel):
    maps: List[Dict[str, Any]]
    task_id: Optional[UUID] = None


class DeleteMapConfigResponse(BaseModel):
    """Response schema for deleting a map configuration."""

    message: str = Field(..., description="Success message")
    deleted_id: UUID = Field(..., description="The ID of the deleted map configuration")


class AssetColumnDataResponse(BaseModel):
    """Response schema for analytical column data used in client-side joins."""

    asset_id: UUID
    column: str
    join_field: str = "fid"
    data: Dict[str, Any] = Field(..., description="Mapping of join_field values to analytical values")


class UpdateMapConfigRequest(BaseModel):
    """Request schema for updating a map configuration."""

    name: Optional[str] = Field(None, description="New name for the map configuration")
    color_scheme: Optional[str] = Field(None, description="Matplotlib color scheme name")
    opacity: Optional[float] = Field(None, ge=0.0, le=1.0, description="Layer opacity (0-1)")
