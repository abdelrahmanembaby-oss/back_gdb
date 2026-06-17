from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.api.v1.auth import get_current_user
from app.core.logging import logger
from app.models.user import User
from app.models.files import Asset, AssetStatus
from app.constants.assets import (
    METADATA_VALIDATION_ERROR_KEY,
    METADATA_ERROR_MESSAGE_KEY,
    VALIDATION_ERROR_CODES,
)
from app.schemas.uploads import (
    UploadInitRequest,
    UploadInitResponse,
    UploadCompleteResponse,
    UploadAssetStateResponse,
    UploadAssetState,
    UploadPreflightRequest,
    UploadPreflightResponse,
)
from app.services.database import database_service
from app.services.upload_service import UploadService
from app.services.storage.gcs import GCSResumableUploadError
from app.constants.formats import find_invalid_uploads, get_allowed_extensions, resolve_file_groups

router = APIRouter()


async def get_session():
    async with database_service.get_session_maker() as session:
        yield session


def _generic_upload_error_detail(code: str, message: str = "Preprocessing failed. Please try again or contact support.") -> dict[str, str]:
    return {"code": code, "message": message}


def _detail_from_value_error(message: str, default_code: str) -> dict[str, str]:
    """Map known user-facing validation errors to safe response payloads."""
    if message.startswith("Unsupported file type(s):"):
        return _generic_upload_error_detail(
            "UNSUPPORTED_FILE_FORMAT",
            "Unsupported file formats were provided.",
        )
    if "missing required sidecars" in message.lower():
        return _generic_upload_error_detail(
            "MISSING_REQUIRED_SIDECARS",
            "The selected dataset is missing required sidecar files.",
        )
    if "requires a world file" in message.lower():
        return _generic_upload_error_detail(
            "MISSING_WORLD_FILE",
            "This file format requires a world file for spatial reference.",
        )
    if message in {"Session not found", "Upload session not found", "Asset not found"}:
        return _generic_upload_error_detail(default_code, message)
    if "cannot be completed from status" in message.lower():
        return _generic_upload_error_detail(
            "UPLOAD_INVALID_STATE",
            "This upload can no longer be completed.",
        )
    return _generic_upload_error_detail(default_code)


@router.post("/init", response_model=UploadInitResponse)
async def init_upload(
    req: Request,
    request: UploadInitRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """Initialize a new asset upload session (resumable upload instructions)."""
    filenames = [f.filename for f in request.files]
    invalid_files = find_invalid_uploads(filenames, ingestion_type=request.ingestion_type)
    if invalid_files:
        raise HTTPException(
            status_code=400,
            detail={
                "message": f"Unsupported file formats: {', '.join(invalid_files)}",
                "allowed": sorted(list(get_allowed_extensions())),
            },
        )

    service = UploadService(db)
    files_meta = [f.model_dump() for f in request.files]
    origin = req.headers.get("Origin")

    try:
        return await service.initialize_upload_session(
            session_id=request.session_id,
            user_id=current_user.id,
            asset_name=request.name,
            files_metadata=files_meta,
            origin=origin,
            ingestion_type=request.ingestion_type,
        )
    except HTTPException:
        raise
    except PermissionError:
        raise HTTPException(status_code=403, detail=_generic_upload_error_detail("UPLOAD_FORBIDDEN", "Not authorized"))
    except ValueError as e:
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=_detail_from_value_error(str(e), "UPLOAD_INIT_INVALID_REQUEST"))
    except GCSResumableUploadError as e:
        raise HTTPException(status_code=e.status_code, detail=_generic_upload_error_detail("UPLOAD_INIT_FAILED", e.user_message))
    except Exception:
        logger.exception("upload_init_failed", path=req.url.path, session_id=str(request.session_id))
        raise HTTPException(status_code=502, detail=_generic_upload_error_detail("UPLOAD_INIT_FAILED"))


@router.post("/preflight", response_model=UploadPreflightResponse)
async def preflight_upload(
    request: UploadPreflightRequest,
    current_user: User = Depends(get_current_user),
):
    """Analyze a list of filenames and group them according to ingestion rules.
    Used by the frontend to show which files are missing or valid for a chosen format.
    """
    try:
        groups = resolve_file_groups(request.filenames, request.ingestion_type)
        return UploadPreflightResponse(groups=groups)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Preflight analysis failed: {str(e)}")


@router.delete("/{upload_id}", status_code=204)
async def cancel_upload(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """Cancel an upload session."""
    service = UploadService(db)
    success = await service.cancel_upload(upload_id, current_user.id)
    if not success:
        raise HTTPException(status_code=404, detail="Upload not found")
    return


@router.post("/{upload_id}/complete", response_model=UploadCompleteResponse)
async def complete_upload(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """Finalize an upload session (marks upload complete and may trigger preprocessing)."""
    service = UploadService(db)

    try:
        result = await service.complete_upload(upload_id, current_user.id)
        if "processing_tasks" not in result:
            result["processing_tasks"] = []
        return result
    except HTTPException:
        raise
    except PermissionError:
        raise HTTPException(status_code=403, detail=_generic_upload_error_detail("UPLOAD_FORBIDDEN", "Not authorized"))
    except ValueError as e:
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=_detail_from_value_error(str(e), "UPLOAD_COMPLETE_INVALID_REQUEST"))
    except Exception:
        logger.exception("upload_complete_failed", upload_id=upload_id, user_id=str(current_user.id))
        raise HTTPException(status_code=502, detail=_generic_upload_error_detail("UPLOAD_COMPLETE_FAILED"))


@router.get("/assets-state", response_model=UploadAssetStateResponse)
async def get_upload_asset_states(
    session_id: UUID = Query(..., description="The session ID to reconcile"),
    asset_ids: List[UUID] = Query(None, description="Optional specific Asset IDs to reconcile"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """Return upload-relevant asset states, including soft-deleted validation failures."""
    from sqlalchemy.orm import selectinload
    if asset_ids:
        stmt = (
            select(Asset)
            .where(
                Asset.id.in_(asset_ids),
                Asset.user_id == current_user.id,
                Asset.deleted_at.is_(None),
            )
            .options(selectinload(Asset.uploads), selectinload(Asset.files))
        )
    else:
        stmt = (
            select(Asset)
            .where(
                Asset.session_id == session_id,
                Asset.user_id == current_user.id,
                Asset.deleted_at.is_(None),
            )
            .options(selectinload(Asset.uploads), selectinload(Asset.files))
        )
    result = await db.execute(stmt)
    assets = result.scalars().all()

    items: list[UploadAssetState] = []
    for asset in assets:
        meta = dict(asset.metadata_ or {})
        
        if "total_size" not in meta:
            meta["total_size"] = sum(u.file_size for u in asset.uploads) if asset.uploads else 0

        failure_code = meta.get(METADATA_VALIDATION_ERROR_KEY)
        failure_message = meta.get(METADATA_ERROR_MESSAGE_KEY)

        # Enforce "Sanitize-by-Default" for metadata.
        # Only allow explicit whitelisted validation errors to be shown to the user.
        # Everything else is masked as generic processing failure.
        if failure_code and failure_code not in VALIDATION_ERROR_CODES:
            meta[METADATA_ERROR_MESSAGE_KEY] = "Processing failed. Please try again or contact support."

        derived_status = asset.status
        if failure_code or failure_message:
            if asset.status in (AssetStatus.FAILED, AssetStatus.CANCELLED):
                derived_status = AssetStatus.FAILED

        items.append(
            UploadAssetState(
                asset_id=asset.id,
                asset_name=asset.name,
                status=derived_status,
                metadata=meta,
                blocking_issues=asset.blocking_issues,
                created_by_task_id=asset.created_by_task_id,
            )
        )

    return UploadAssetStateResponse(assets=items)
