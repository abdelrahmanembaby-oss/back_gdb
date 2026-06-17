"""Overture Maps Ingest API — receives a bounding box and theme list from the
frontend, then dispatches an internal tool via TaskDispatcher that uses
STAC+PyArrow to extract matching features from Overture's public GeoParquet on S3.
"""

from __future__ import annotations

from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select as _select

from app.api.v1.auth import get_current_user
from app.models.user import User
from app.models.session import Session
from app.models.files import Asset, AssetStatus
from app.services.database import database_service
from app.services.assets.service import asset_service
from app.core.logging import logger

router = APIRouter(tags=["overture"])


# ─── Request / Response Models ────────────────────────────────────────────────

class BoundingBox(BaseModel):
    south: float
    north: float
    west: float
    east: float


class OvertureIngestRequest(BaseModel):
    session_id: str = Field(..., description="UUID of the target session")
    themes: List[str] = Field(
        ...,
        description="List of Overture themes to ingest, e.g. ['buildings', 'transportation']",
    )
    bbox: BoundingBox = Field(..., description="Bounding box for the area of interest")


class OvertureIngestResponse(BaseModel):
    tasks: List[dict]
    message: str = "Overture data is being extracted and will appear in your files shortly."


# ─── Theme validation ─────────────────────────────────────────────────────────

VALID_THEMES = {"buildings", "transportation", "places", "base", "divisions", "addresses"}


# ─── Endpoint ─────────────────────────────────────────────────────────────────

@router.post("/overture/ingest", response_model=OvertureIngestResponse, status_code=202)
async def ingest_overture(
    req: OvertureIngestRequest,
    user: User = Depends(get_current_user),
):
    """Accept a bounding box and list of Overture themes, then dispatch a
    background tool for each theme via the canonical TaskDispatcher pipeline.
    """
    session_uuid = UUID(req.session_id)

    # Validate themes
    invalid_themes = [t for t in req.themes if t not in VALID_THEMES]
    if invalid_themes:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown Overture themes: {invalid_themes}. "
                   f"Valid themes: {sorted(VALID_THEMES)}",
        )

    if not req.themes:
        raise HTTPException(status_code=400, detail="At least one theme is required.")

    # Validate session ownership (same as imagery.py)
    async with database_service.get_session_maker() as db:
        stmt = _select(Session).where(Session.id == session_uuid, Session.deleted_at.is_(None))
        result = await db.execute(stmt)
        session_row = result.scalars().first()
        if not session_row or session_row.user_id != user.id:
            raise HTTPException(status_code=403, detail="Session not found or not owned by user")

    from app.core.execution.dispatcher import TaskDispatcher

    task_results = []

    for theme in req.themes:
        display_name = theme.replace("_", " ").title()

        # ── Create tracking asset (same pattern as imagery_ui) ────────────
        # This makes the asset appear in the Data Catalog immediately with
        # an IngestProgressBar (status=pending_ingest).
        async with database_service.get_session_maker() as db:
            asset_name = await asset_service.ensure_unique_name(
                db, session_uuid, f"Overture {display_name}"
            )
            asset = Asset(
                user_id=user.id,
                session_id=session_uuid,
                kind="vector",
                name=asset_name,
                status=AssetStatus.PENDING_INGEST,
                asset_role="standalone",
                metadata_={
                    "source": "overture_ingest",
                    "theme": theme,
                    "ingest_status": "Starting background job...",
                },
            )
            db.add(asset)
            await db.flush()
            tracking_asset_id = str(asset.id)
            await db.commit()

        task = await TaskDispatcher.dispatch(
            session_id=req.session_id,
            name="overture_ui_ingest",
            args={
                "theme": theme,
                "save_name": f"Overture {display_name}",
                "bbox_west": req.bbox.west,
                "bbox_south": req.bbox.south,
                "bbox_east": req.bbox.east,
                "bbox_north": req.bbox.north,
                "tracking_asset_id": tracking_asset_id,
            },
            user_id=user.id,
            tool_display_name=f"Ingesting Overture {display_name}",
            is_background=True,
        )

        task_results.append({
            "task_id": str(task.id),
            "theme": theme,
            "asset_id": tracking_asset_id,
            "status": "processing",
        })

        logger.info(
            f"[Overture Ingest] Dispatched 'overture_ui_ingest' for "
            f"theme={theme} task_id={task.id} tracking_asset={tracking_asset_id}"
        )

    return OvertureIngestResponse(
        tasks=task_results,
        message=f"Extracting {len(req.themes)} Overture layer(s). "
                f"They will appear in your files shortly.",
    )

