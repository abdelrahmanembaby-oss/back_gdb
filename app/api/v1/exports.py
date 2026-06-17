"""Export API endpoints — create, list, download, and delete asset exports."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user
from app.core.logging import logger
from app.models.exports import ExportStatus
from app.models.user import User
from app.services.database import database_service
from app.services.exports.service import export_service

router = APIRouter()


async def get_db():
    async with database_service.get_session_maker() as session:
        yield session


# --- Schemas ---

class ExportCreateRequest(BaseModel):
    asset_id: UUID
    session_id: UUID
    requested_format: str
    target_crs: str | None = None


class ExportResponse(BaseModel):
    id: UUID
    asset_id: UUID
    session_id: UUID
    requested_format: str
    status: str
    size_bytes: int | None = None
    expires_at: str | None = None
    created_at: str
    task_id: UUID | None = None
    asset_name: str | None = None
    error_message: str | None = None
    target_crs: str | None = None

    @classmethod
    def from_orm(cls, export) -> "ExportResponse":
        meta = export.metadata_ or {}
        return cls(
            id=export.id,
            asset_id=export.asset_id,
            session_id=export.session_id,
            requested_format=export.requested_format,
            status=export.status,
            size_bytes=export.size_bytes,
            expires_at=export.expires_at.isoformat() if export.expires_at else None,
            created_at=export.created_at.isoformat(),
            task_id=export.created_by_task_id,
            asset_name=meta.get("asset_name"),
            error_message=meta.get("error_message"),
            target_crs=meta.get("target_crs"),
        )


class ExportsListResponse(BaseModel):
    exports: list[ExportResponse]


# --- Routes ---

@router.post("", response_model=ExportResponse)
async def create_export(
    request: ExportCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Request an export of an asset to a specific format."""
    try:
        export = await export_service.create_export(
            db=db,
            asset_id=request.asset_id,
            session_id=request.session_id,
            user_id=current_user.id,
            requested_format=request.requested_format,
            target_crs=request.target_crs,
        )
        return ExportResponse.from_orm(export)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(e))
    except Exception as e:
        logger.error(f"create_export failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create export")


@router.get("", response_model=ExportsListResponse)
async def list_exports(
    session_id: UUID = Query(...),
    asset_id: UUID | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all exports for a session, optionally filtered by asset."""
    exports = await export_service.list_exports(db=db, session_id=session_id, asset_id=asset_id)
    return ExportsListResponse(exports=[ExportResponse.from_orm(e) for e in exports])


@router.get("/{export_id}/download")
async def download_export(
    export_id: UUID,
    session_id: UUID = Query(...),
    token: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """Generate a signed GCS URL for a ready export and redirect."""
    from fastapi.responses import RedirectResponse
    from app.utils.auth import verify_token

    try:
        user_id, _ = verify_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    try:
        signed_url = await export_service.get_download_url(
            db=db,
            export_id=export_id,
            session_id=session_id,
            user_id=UUID(user_id),
        )
        return RedirectResponse(url=signed_url)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Access denied")
    except ValueError as e:
        status_code = 404 if "not found" in str(e).lower() or "expired" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(e))
    except Exception as e:
        logger.error(f"download_export failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate download link")


@router.post("/{export_id}/cancel", status_code=204)
async def cancel_export(
    export_id: UUID,
    session_id: UUID = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a pending or processing export and revoke its task."""
    try:
        await export_service.cancel_export(db=db, export_id=export_id, session_id=session_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Access denied")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"cancel_export failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to cancel export")


@router.delete("/{export_id}", status_code=204)
async def delete_export(
    export_id: UUID,
    session_id: UUID = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel/delete an export and remove its GCS file."""
    try:
        await export_service.delete_export(db=db, export_id=export_id, session_id=session_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Access denied")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"delete_export failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete export")

    try:
        from app.services.assets.service import asset_service
        await asset_service.publish_storage_update(current_user.id)
    except Exception as e:
        logger.warning(f"Failed to publish storage-update SSE after export delete: {e}")
