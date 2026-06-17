from typing import List, Optional, Dict, Any
from uuid import UUID
from pydantic import BaseModel

class FileMetadata(BaseModel):
    filename: str
    size_bytes: int

class UploadPreflightRequest(BaseModel):
    filenames: List[str]
    ingestion_type: str

class UploadFileGroup(BaseModel):
    name: str
    stem: str
    files: List[str]
    is_complete: bool
    missing: List[str]
    has_primary: bool

class UploadPreflightResponse(BaseModel):
    groups: List[UploadFileGroup]

class UploadInitRequest(BaseModel):
    session_id: UUID
    name: str
    files: List[FileMetadata]
    ingestion_type: str | None = None # 🚀 New: Format selected by user (e.g. shapefile)

class UploadInstruction(BaseModel):
    upload_id: str
    filename: str
    file_format: str
    upload_url: str
    upload_type: str = "resumable"
    resume_offset: int = 0
    already_completed: bool = False

class UploadInitResponse(BaseModel):
    asset_id: UUID
    asset_name: str
    preprocessing_enabled: bool = True
    files: List[UploadInstruction]

class UploadCompleteResponse(BaseModel):
    upload_status: str
    asset_status: str
    final_path: str
    processing_tasks: List[UUID] = []
    already_completed: bool = False
    failure_code: Optional[str] = None
    failure_message: Optional[str] = None
    blocking_issues: Optional[List[Dict[str, Any]]] = None


class UploadAssetState(BaseModel):
    asset_id: UUID
    asset_name: Optional[str] = None
    status: str
    metadata: Optional[Dict[str, Any]] = None
    blocking_issues: Optional[List[Dict[str, Any]]] = None
    created_by_task_id: Optional[UUID] = None


class UploadAssetStateResponse(BaseModel):
    assets: List[UploadAssetState]
