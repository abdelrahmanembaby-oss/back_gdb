"""Shared tool-side asset adapter and path resolution helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings
from app.sdk import db as sdk_db
from app.sdk import storage


@dataclass(frozen=True)
class ResolvedFile:
    """Normalized tool-facing view of an asset file slot."""

    filename: str
    storage_path: str
    file_format: str
    purpose: str
    status: str
    deleted_at: Any
    metadata: dict[str, Any]
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ResolvedFile":
        return cls(
            filename=data.get("filename") or "",
            storage_path=data.get("storage_path") or "",
            file_format=data.get("file_format") or "",
            purpose=data.get("purpose") or "",
            status=data.get("status") or "",
            deleted_at=data.get("deleted_at"),
            metadata=dict(data.get("metadata_") or {}),
            raw=data,
        )

    @property
    def is_active(self) -> bool:
        return self.status == "active" and not self.deleted_at


@dataclass(frozen=True)
class ResolvedAsset:
    """Normalized tool-facing view of an asset."""

    id: str
    name: str
    kind: Optional[str]
    status: Optional[str]
    root_asset_id: Optional[str]
    parent_asset_id: Optional[str]
    metadata: dict[str, Any]
    files: tuple[ResolvedFile, ...]
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ResolvedAsset":
        return cls(
            id=str(data.get("id") or ""),
            name=data.get("name") or "",
            kind=data.get("kind"),
            status=data.get("status"),
            root_asset_id=str(data.get("root_asset_id")) if data.get("root_asset_id") else None,
            parent_asset_id=str(data.get("parent_asset_id")) if data.get("parent_asset_id") else None,
            metadata=dict(data.get("metadata_") or {}),
            files=tuple(ResolvedFile.from_dict(f) for f in (data.get("files") or [])),
            raw=data,
        )

    def require_kind(self, expected_kind: str) -> "ResolvedAsset":
        if self.kind != expected_kind:
            raise ValueError(f"Asset {self.id} is not a {expected_kind}")
        return self

    def get_file(
        self,
        *,
        file_format: Optional[str] = None,
        purpose: Optional[str] = None,
        active_only: bool = True,
    ) -> Optional[ResolvedFile]:
        for file_info in self.files:
            if active_only and not file_info.is_active:
                continue
            if file_format and file_info.file_format != file_format:
                continue
            if purpose and file_info.purpose != purpose:
                continue
            return file_info
        return None

    def local_path(self) -> Path:
        return storage.get_path(self.id)


def resolve_asset(asset_id: str, *, expected_kind: Optional[str] = None) -> Optional[ResolvedAsset]:
    """Resolve a tool-facing asset from SDK runtime data."""
    asset = sdk_db.get_asset(asset_id)
    if not asset:
        return None
    resolved = ResolvedAsset.from_dict(asset)
    if expected_kind:
        resolved.require_kind(expected_kind)
    return resolved


def resolve_asset_local_file(
    asset_id: str,
    session_id: str,
    *,
    preferred_file_format: Optional[str] = None,
) -> Path:
    """Resolve an asset ID to a concrete local file path for tool-side readers.

    This is for tools that need the physical file on disk, not SQL metadata.
    It resolves the asset through the DB proxy, selects an active file slot,
    then downloads that exact GCS object through the storage SDK.
    """
    resolved = sdk_db.resolve_asset_sql_for_tool(asset_id, session_id)
    files = resolved.get("files") or []
    active_files = [f for f in files if f.get("status") == "active" and not f.get("deleted_at")]
    file_info = None
    if preferred_file_format:
        file_info = next((f for f in active_files if f.get("file_format") == preferred_file_format), None)
    if file_info is None and active_files:
        file_info = active_files[0]
    storage_path = (file_info or {}).get("storage_path")
    if not storage_path:
        raise ValueError(f"Asset {asset_id} not found")
    return storage.get_path(f"gs://{settings.storage.gcs_bucket}/{storage_path}")
