"""File model for tracking user uploads and agent-generated files."""

from typing import TYPE_CHECKING, Optional, Any, Dict, List
from enum import Enum
from uuid import UUID
from sqlalchemy import String, ForeignKey, Boolean, BigInteger
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from app.models.base import Base, BaseModel, SoftDeleteMixin

if TYPE_CHECKING:
    from app.models.session import Session


# ==============================================================================
# DATA-CENTRIC ARCHITECTURE
# ==============================================================================


class AssetStatus(str, Enum):
    """Status of an asset."""

    UPLOADING = "uploading"
    PENDING_INGEST = "pending_ingest"
    SCOUTING = "scouting"
    PROCESSING = "processing"
    ACTION_REQUIRED = "action_required"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AssetFileStatus(str, Enum):
    """Status of a physical file."""

    ACTIVE = "active"
    PURGED = "purged"  # GCS file deleted during preprocessing; record kept for audit


class Asset(Base, BaseModel, SoftDeleteMixin):
    """1. ASSETS — The dataset record the user owns.

    One row = one geospatial dataset.
    """

    __tablename__ = "assets"

    # User ID is a UUIDv7
    user_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), index=True, nullable=False)

    # Session ID is a UUIDv7 FK
    session_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("session.id", ondelete="CASCADE"), index=True, nullable=True
    )

    kind: Mapped[str] = mapped_column(String, nullable=False)  # vector | raster | tabular
    root_asset_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL"), index=True, nullable=True
    )
    parent_asset_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL"), index=True, nullable=True
    )
    container_asset_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL"), index=True, nullable=True
    )
    asset_role: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)

    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default=AssetStatus.UPLOADING, nullable=False)
    blocking_issues: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(
        JSONB,
        nullable=True,
    )

    # Source tracking
    source: Mapped[str] = mapped_column(String, default="user_upload", nullable=False)

    # Created By Task ID is now a UUID
    created_by_task_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("task.id", ondelete="SET NULL"), nullable=True
    )

    # Dataset metadata (e.g., total bounds, CRS)
    metadata_: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, name="metadata", nullable=True)

    # Relationships
    session: Mapped[Optional["Session"]] = relationship(back_populates="assets")
    files: Mapped[List["AssetFile"]] = relationship(
        back_populates="asset",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    uploads: Mapped[List["Upload"]] = relationship(
        back_populates="asset",
        cascade="all, delete-orphan",
    )

    @property
    def is_standalone(self) -> bool:
        """True when this asset is a single-layer, non-derived physical asset."""
        return self.asset_role == "standalone"

    @property
    def live_files(self) -> List["AssetFile"]:
        """Active files only — excludes purged (GCS-deleted) or soft-deleted records."""
        return [f for f in self.files if f.status == AssetFileStatus.ACTIVE and not f.is_deleted]

    @property
    def geoparquet_data_files(self) -> List["AssetFile"]:
        """All active queryable GeoParquet data files for this asset."""
        return [
            f
            for f in self.live_files
            if f.file_format == "geoparquet" and f.purpose == "data"
        ]

    @property
    def geoparquet_data_parts(self) -> List["AssetFile"]:
        """Canonical partitioned GeoParquet parts, when the asset uses that layout."""
        parts = []
        for file in self.geoparquet_data_files:
            metadata = file.metadata_ or {}
            if metadata.get("tile_storage_layout") == "canonical_partitioned_geoparquet":
                parts.append(file)
        return sorted(
            parts,
            key=lambda f: (
                str((f.metadata_ or {}).get("zoom_band") or ""),
                int((f.metadata_ or {}).get("part_index") or 0),
                str((f.metadata_ or {}).get("part_id") or ""),
            ),
        )

    @property
    def geoparquet(self) -> Optional["AssetFile"]:
        """Returns the primary .geoparquet file record."""
        files = self.geoparquet_data_files
        return next(
            (
                f for f in files
                if (f.metadata_ or {}).get("tile_storage_layout") != "canonical_partitioned_geoparquet"
            ),
            None,
        )

    @property
    def duckdb_tile_runtime(self) -> Optional["AssetFile"]:
        """Returns the DuckDB/Yosegi tile runtime GeoParquet record."""
        return next((f for f in self.live_files if f.file_format == "geoparquet" and f.purpose == "tile_runtime"), None)

    @property
    def cog(self) -> Optional["AssetFile"]:
        """Returns the primary .cog file record."""
        return next((f for f in self.live_files if f.file_format == "cog"), None)

    @property
    def pmtiles(self) -> Optional["AssetFile"]:
        """Returns the visualization (PMTiles) record."""
        return next((f for f in self.live_files if f.file_format == "pmtiles"), None)

    @property
    def original(self) -> Optional["AssetFile"]:
        """Returns the untouched user upload."""
        return next((f for f in self.live_files if f.purpose == "original"), None)

    @property
    def primary(self) -> Optional["AssetFile"]:
        """The best available data file for processing or downloading.

        Prioritizes optimized formats (GeoParquet, COG), then the original upload.
        """
        return (
            self.geoparquet
            or self.cog
            or self.original
            or next(
                (f for f in self.live_files if f.purpose == "data"), self.live_files[0] if self.live_files else None
            )
        )

    @property
    def total_size_bytes(self) -> int:
        """Display size for the asset — data file only (geoparquet/COG/original).

        Shows what the user thinks of as "the file size". Viz derivatives (pmtiles)
        are excluded here; they are counted in storage usage totals but not shown per-file.
        """
        data_files = [f for f in self.live_files if f.purpose == "data"]
        if data_files:
            return sum(int(f.size_bytes or 0) for f in data_files)
        original = next((f for f in self.live_files if f.purpose == "original"), None)
        return original.size_bytes if original else 0


class AssetFile(Base, BaseModel, SoftDeleteMixin):
    """2. ASSET_FILES — Physical files that belong to an asset.

    One row = one physical file in storage.
    """

    __tablename__ = "asset_files"

    asset_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )

    file_format: Mapped[str] = mapped_column(String, nullable=False)  # geoparquet | cog | pmtiles | shp | csv | etc.
    purpose: Mapped[str] = mapped_column(
        String,
        default="data",
        nullable=False,
    )  # data=queryable/processable, viz=render-only derivative, original=user upload, sidecar=companion file

    filename: Mapped[str] = mapped_column(String, nullable=False)

    # abstracting gcs_path to storage_path to support local/s3/gcs
    storage_path: Mapped[str] = mapped_column(String, nullable=False)

    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    source: Mapped[str] = mapped_column(String, default="user_upload", nullable=False)

    # Created By Task ID is now a UUID
    created_by_task_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("task.id", ondelete="SET NULL"), nullable=True
    )

    status: Mapped[str] = mapped_column(String, default=AssetFileStatus.ACTIVE, nullable=False)

    # Metadata for the physical file (e.g., zoom levels for PBF)
    metadata_: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, name="metadata", nullable=True)

    # Relationships
    asset: Mapped["Asset"] = relationship(back_populates="files")


class UploadStatus(str, Enum):
    """Status of an upload session."""

    UPLOADING = "uploading"
    COMPLETING = "completing"  # Transient state: file stitching in progress
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Upload(Base, BaseModel):
    """3. UPLOADS — Transient upload sessions (HOW bytes move).

    One row = one upload session = one physical file transfer.
    On /complete, the Upload record is marked completed and an AssetFile is created.
    """

    __tablename__ = "uploads"

    asset_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )

    upload_type: Mapped[str] = mapped_column(String, nullable=False)  # single | resumable | tool_output

    # Intent metadata (stored here before promotion to AssetFile)
    filename: Mapped[str] = mapped_column(String, nullable=False)
    file_format: Mapped[str] = mapped_column(String, nullable=False)
    purpose: Mapped[str] = mapped_column(String, default="data", nullable=False)

    # Cloud Storage details
    object_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Tracking
    upload_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)

    status: Mapped[str] = mapped_column(String, default=UploadStatus.UPLOADING, nullable=False)

    # Relationships
    asset: Mapped["Asset"] = relationship(back_populates="uploads")
