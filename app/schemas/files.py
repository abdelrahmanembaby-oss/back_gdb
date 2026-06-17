from typing import List, Optional, Dict, Any
from uuid import UUID
from pydantic import BaseModel, Field


class FileInfo(BaseModel):
    """Schema for individual file information in a session."""

    name: str = Field(..., description="Display name of the asset")
    display_name: Optional[str] = Field(None, description="User-facing label without a file extension suffix")
    asset_id: UUID = Field(..., description="Unique ID of the asset (Primary Handle)")
    asset_alias: Optional[str] = Field(None, description="Short session-local alias for LLM/tool use")
    kind: str = Field(..., description="Asset kind: vector | raster | tabular")
    size: Optional[str] = Field(None, description="Total size in human-readable format")
    size_bytes: Optional[int] = Field(None, description="Total size in bytes")
    last_modified: Optional[str] = Field(None, description="Last modification timestamp in ISO format")
    created_at: Optional[str] = Field(None, description="Creation timestamp in ISO format")
    file_format: Optional[str] = Field(None, description="Canonical format: geoparquet | cog | etc.")

    status: Optional[str] = Field(
        "ready",
        description="Status of the asset (uploading, pending_ingest, scouting, processing, action_required, ready, failed)",
    )
    blocking_issues: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="User-actionable blocking issues that keep the asset out of the ready state",
    )
    metadata: Optional[Dict[str, Any]] = Field(None, description="Rich metadata for the asset")
    # Lineage flags (top-level columns on assets)
    asset_role: Optional[str] = Field(None, description="Asset role (standalone)")
    root_asset_id: Optional[UUID] = Field(None, description="Root asset ID for derived or container lineage")
    parent_asset_id: Optional[UUID] = Field(None, description="Parent asset ID for derived lineage")
    container_asset_id: Optional[UUID] = Field(None, description="Container asset ID for layer children")
    can_map: bool = Field(False, description="Whether the asset is ready for map visualization (has COG/PMTiles)")


class StorageFileInfo(FileInfo):
    """Extended file info with session context for storage usage."""
    session_id: UUID = Field(..., description="ID of the session owning the file")
    session_name: Optional[str] = Field(None, description="Name of the session")


class ListFilesResponse(BaseModel):
    """Response schema for listing session files."""

    files: List[FileInfo] = Field(..., description="List of files in the session")


class ContainerManifestResponse(BaseModel):
    """Full discovered inventory for a structured container asset."""

    asset_id: UUID = Field(..., description="Parent container asset ID")
    container_type: Optional[str] = Field(None, description="Container type: filegdb | netcdf | zarr")
    source_filename: Optional[str] = Field(None, description="Original uploaded filename")
    processing_status: Optional[str] = Field(None, description="Container-level processing status")
    child_count: int = Field(0, description="Total discovered children/items")
    usable_child_count: int = Field(0, description="Discovered items ready for map/table use")
    failed_child_count: int = Field(0, description="Discovered items that failed conversion")
    metadata_only_count: int = Field(0, description="Discovered items exposed as metadata only")
    action_required_count: int = Field(0, description="Discovered items waiting for user action")
    vector_child_count: int = Field(0, description="Discovered vector feature classes")
    raster_child_count: int = Field(0, description="Discovered raster or mosaic datasets")
    table_child_count: int = Field(0, description="Discovered non-spatial tables")
    advanced_metadata_count: int = Field(0, description="Advanced/read-only GDB objects surfaced as metadata")
    hierarchy_groups: List[Dict[str, Any]] = Field(default_factory=list, description="Logical groups discovered inside the container")
    domains: List[Dict[str, Any]] = Field(default_factory=list, description="FileGDB domain summaries")
    subtypes: List[Dict[str, Any]] = Field(default_factory=list, description="FileGDB subtype summaries")
    relationships: List[Dict[str, Any]] = Field(default_factory=list, description="FileGDB relationship summaries")
    attachments: List[Dict[str, Any]] = Field(default_factory=list, description="FileGDB attachment summaries")
    spatial_refs: List[Dict[str, Any]] = Field(default_factory=list, description="FileGDB spatial reference summaries")
    internal_system_tables: List[Dict[str, Any]] = Field(default_factory=list, description="Internal FileGDB system tables hidden from the normal catalog tree")
    raster_support: List[Dict[str, Any]] = Field(default_factory=list, description="Raster/mosaic discovery status")
    runtime_capabilities: Dict[str, Any] = Field(default_factory=dict, description="Runtime support detected for the container driver")
    rebuild_support: Dict[str, Any] = Field(default_factory=dict, description="Full-container rebuild support and limitations")
    manifest: List[Dict[str, Any]] = Field(default_factory=list, description="Discovered container inventory")


class UploadFilesResponse(BaseModel):
    message: str
    session_id: UUID
    processing_tasks: Optional[List[UUID]] = Field(default_factory=list)


class DeleteFileResponse(BaseModel):
    """Response schema for delete endpoint."""

    message: str = Field(..., description="Status message describing what was deleted")


class RenameAssetRequest(BaseModel):
    asset_id: UUID = Field(..., description="Unique ID of the asset to rename")
    name: str = Field(..., description="New name for the asset")


class RenameAssetResponse(BaseModel):
    asset_id: UUID = Field(..., description="Unique ID of the asset renamed")
    name: str = Field(..., description="Updated name for the asset")


class AssignCrsRequest(BaseModel):
    asset_id: UUID = Field(..., description="Unique ID of the asset to update")
    crs: str = Field(..., description="CRS identifier like EPSG:4326")


class AssignCrsResponse(BaseModel):
    asset_id: UUID = Field(..., description="Unique ID of the asset updated")
    status: str = Field(..., description="Updated asset status")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Updated asset metadata")
    blocking_issues: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="Remaining user-actionable blocking issues after assignment",
    )


class CrsOption(BaseModel):
    authority: str = Field(..., description="CRS authority, e.g. EPSG")
    code: str = Field(..., description="Authority code, e.g. 4326")
    crs: str = Field(..., description="Combined CRS identifier, e.g. EPSG:4326")
    name: str = Field(..., description="Human-readable CRS name")
    type: Optional[str] = Field(None, description="CRS type, e.g. PROJECTED_CRS")
    area_of_use: Optional[str] = Field(None, description="Area of use label")


class CrsSearchResponse(BaseModel):
    items: List[CrsOption] = Field(..., description="Matching CRS options")


class FileRowsResponse(BaseModel):
    """Response schema for returning file rows (preview)."""

    columns: List[str] = Field(..., description="List of column names")
    rows: List[dict] = Field(..., description="Paginated rows of the file")
    total: int = Field(..., description="Total number of rows in the file")
    absolute_total: Optional[int] = Field(None, description="Absolute total number of rows without filters")
    page: int = Field(..., description="Current page number")
    page_size: int = Field(..., description="Number of rows per page")
    is_optimized: bool = Field(False, description="Whether the preview is served from an optimized GeoParquet version")


class VectorEditResponse(BaseModel):
    asset_id: UUID = Field(..., description="Edited asset id")
    operation: str = Field(..., description="Edit operation name")
    message: str = Field(..., description="User-facing edit summary")
    tile_version: Optional[Any] = Field(None, description="Updated tile version, when changed")
    schema_version: Optional[Any] = Field(None, description="Updated schema version, when changed")
    data_version: Optional[Any] = Field(None, description="Updated data version, when changed")
    row_count: Optional[int] = Field(None, description="Number of rows affected by row edits")
    edit_seq: Optional[int] = Field(None, description="Delta layer edit sequence number")
    delta_layer: Optional[Dict[str, Any]] = Field(None, description="Delta layer status summary")
    compaction_required: Optional[bool] = Field(None, description="Whether this edit crossed the compaction threshold")
    compaction_reasons: Optional[List[str]] = Field(None, description="Threshold reasons that requested compaction")
    auto_compaction: Optional[Dict[str, Any]] = Field(None, description="Auto-compaction outcome, if attempted")
    affected_bbox: Optional[List[float]] = Field(None, description="Edited feature bounds, when available")
    map_freshness: Optional[str] = Field(None, description="Map freshness after edit")


class RenameColumnEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    old_name: str = Field(..., min_length=1, description="Existing column name")
    new_name: str = Field(..., min_length=1, description="New column name")


class AddColumnEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    name: str = Field(..., min_length=1, description="New column name")
    column_type: str = Field("VARCHAR", description="Logical column type")
    default: Optional[Any] = Field(None, description="Default value exposed by the overlay")


class HideColumnEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    name: str = Field(..., min_length=1, description="Column name to hide")


class UpdateRowsEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    fids: List[str] = Field(..., min_length=1, description="Feature ids to update")
    column: str = Field(..., min_length=1, description="Column to update")
    value: Optional[Any] = Field(None, description="New value")
    operation_id: Optional[str] = Field(None, description="Confirmed dry-run operation id")


class DeleteRowsEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    fids: List[str] = Field(..., min_length=1, description="Feature ids to delete")
    operation_id: Optional[str] = Field(None, description="Confirmed dry-run operation id")


class InsertRowsEditRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    rows: List[Dict[str, Any]] = Field(..., min_length=1, description="Rows/features to insert through the edit layer")
    operation_id: Optional[str] = Field(None, description="Confirmed dry-run operation id")


class VectorEditDryRunRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    operation: str = Field(..., description="update_rows | delete_rows | insert_rows")
    fids: List[str] = Field(default_factory=list, description="Feature ids to update/delete")
    column: Optional[str] = Field(None, description="Column to update")
    value: Optional[Any] = Field(None, description="New value")
    rows: List[Dict[str, Any]] = Field(default_factory=list, description="Rows/features to insert")


class VectorEditDryRunResponse(BaseModel):
    asset_id: UUID = Field(..., description="Asset to edit")
    operation: str = Field(..., description="Edit operation")
    operation_id: str = Field(..., description="Confirmation token for execution")
    row_count: int = Field(..., description="Estimated rows affected")
    safety_level: str = Field(..., description="small | medium | large | dangerous")
    proposed_changes: Dict[str, Any] = Field(default_factory=dict, description="Resolved edit changes")
    warnings: List[Dict[str, Any]] = Field(default_factory=list, description="Relationship/attachment/safety warnings")


class CompactVectorEditsRequest(BaseModel):
    asset_id: UUID = Field(..., description="Asset whose edit layer should be compacted")
    force: bool = Field(False, description="Compact even if the threshold has not been reached")


class FileFeatureResponse(BaseModel):
    """Response schema for a single feature geometry lookup."""

    fid: str = Field(..., description="Feature ID used for lookup")
    geometry: Optional[Dict[str, Any]] = Field(None, description="GeoJSON geometry")
    properties: Optional[Dict[str, Any]] = Field(None, description="Row attributes")


class FileFeaturePageResponse(BaseModel):
    """Response schema for locating which preview page contains a feature."""

    fid: str = Field(..., description="Feature ID used for lookup")
    page: int = Field(..., description="1-based table page containing the feature")
    page_size: int = Field(..., description="Page size used for pagination")
    row_number: int = Field(..., description="1-based row position in the preview order")


class FileFeaturesResponse(BaseModel):
    """Response schema for multiple feature geometry lookups."""

    features: List[FileFeatureResponse] = Field(..., description="List of feature geometries")


class FileFeatureBoundsResponse(BaseModel):
    """Response schema for bounds of multiple features."""

    bounds_wgs84: Optional[List[float]] = Field(
        None,
        description="WGS84 bounds [minX, minY, maxX, maxY] for selected features",
    )


class FileFeatureIdListRequest(BaseModel):
    asset_id: UUID = Field(..., description="The unique ID of the asset to query")
    fids: List[str] = Field(default_factory=list, description="Feature ID values")
    layer: Optional[str] = Field(None, description="Optional layer hint for multi-layer sources")


class AttributeRule(BaseModel):
    field: str = Field(..., description="Column name to filter")
    op: str = Field(
        ...,
        description=(
            "Operator. Supported by type: "
            "text(eq, neq, contains, starts_with, ends_with, in, is_null, is_not_null, is_empty, is_not_empty); "
            "number/date(eq, neq, gt, gte, lt, lte, between, in, is_null, is_not_null); "
            "boolean(eq, neq, in, is_null, is_not_null)"
        ),
    )
    value: Optional[Any] = Field(None, description="Value payload (scalar, list for IN/BETWEEN, or null for null/empty operators)")


class FeatureIdQueryRequest(BaseModel):
    asset_id: UUID
    rules: List[AttributeRule] = Field(..., description="List of AND-ed rules (1-3)")
    limit: int = Field(20000, description="Max number of fids to return")


class FeatureIdQueryResponse(BaseModel):
    fids: List[str] = Field(..., description="Matching feature ids")


class FileRowsQueryRequest(BaseModel):
    asset_id: UUID = Field(..., description="The unique ID of the asset to preview")
    page: int = Field(1, ge=1, description="1-based page number")
    page_size: int = Field(15, ge=1, le=100, description="Number of rows per page")
    layer: Optional[str] = Field(None, description="Optional layer hint for multi-layer sources")
    rules: List[AttributeRule] = Field(..., description="List of AND-ed rules (1-3)")


class DownloadFileResponse(BaseModel):
    """Optional schema for download endpoint; mostly returns a file/stream."""

    filename: str = Field(..., description="Name of the file downloaded")
    asset_id: UUID = Field(..., description="ID of the asset downloaded")
    content_type: str = Field(..., description="MIME type of the file")


class StorageUsageResponse(BaseModel):
    """Response schema for storage usage endpoint."""

    total_bytes: int = Field(..., description="Total storage used in bytes")
    total_size: str = Field(..., description="Total storage used in human-readable format")
    total_assets: int = Field(..., description="Total number of assets for the user")
    pending_upload_bytes: int = Field(..., description="Total size of in-flight uploads in bytes")
    pending_upload_size: str = Field(..., description="Total size of in-flight uploads in human-readable format")
    session_count: int = Field(..., description="Number of sessions included in the calculation")
    max_storage_gb: int = Field(..., description="Maximum storage allowed per user in GB")
    remaining_bytes: int = Field(..., description="Remaining available storage in bytes")
    remaining_size: str = Field(..., description="Remaining available storage in human-readable format")
    files: List[StorageFileInfo] = Field(default_factory=list, description="List of all files across sessions")


class SupportedFormatConfig(BaseModel):
    ingestion_type: str = Field(..., description="Ingestion format identifier (for validation rules)")
    label: str = Field(..., description="Human-readable label for the format")
    kind: Optional[str] = Field(None, description="Asset kind produced by this format")
    primaryExt: str = Field(..., description="Primary extension for the format")
    required: List[str] = Field(default_factory=list, description="Required companion extensions")
    requiredOneOf: List[str] = Field(
        default_factory=list,
        description="At least one of these companion extensions is required",
    )
    optional: List[str] = Field(default_factory=list, description="Optional companion extensions")
    compound: List[str] = Field(
        default_factory=list,
        description="Compound sidecar extensions appended to the full filename (e.g. .tif.ovr, .tif.aux.xml)",
    )
    alternatePrimaryExts: List[str] = Field(
        default_factory=list,
        description="Alternate primary extensions accepted as standalone uploads",
    )
    isDirectory: bool = Field(False, description="Whether the format is a directory upload")
    active: bool = Field(True, description="Whether the format is enabled in the UI")


class RebuildContainerRequest(BaseModel):
    asset_id: UUID = Field(..., description="Parent container asset ID to rebuild")
    include_derived_outputs: bool = Field(False, description="Include derived child outputs when rebuild is supported")


class RebuildContainerResponse(BaseModel):
    asset_id: UUID = Field(..., description="Parent container asset ID")
    status: str = Field(..., description="Rebuild request status")
    error_code: Optional[str] = Field(None, description="Machine-readable reason when rebuild is unavailable")
    message: str = Field(..., description="User-facing message")
    export_id: Optional[UUID] = Field(None, description="Export job ID for the rebuilt container package")
    task_id: Optional[UUID] = Field(None, description="Background task ID processing the rebuild")


class SupportedFormatsResponse(BaseModel):
    formats: Dict[str, SupportedFormatConfig] = Field(
        ...,
        description="Map of format labels to configuration",
    )
