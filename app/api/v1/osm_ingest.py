"""OSM Ingest API — receives GeoJSON from the frontend and dispatches
a Celery task to convert it to GeoParquet and register it as an Asset.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.api.v1.auth import get_current_user
from app.models.user import User
from app.models.session import Session
from app.models.files import Asset, AssetStatus
from app.services.database import database_service
from app.services.assets.service import asset_service
from app.constants.assets import AssetKind
from app.core.logging import logger

router = APIRouter(tags=["osm"])


# ─── Request / Response Models ────────────────────────────────────────────────

class BoundingBox(BaseModel):
    south: float
    north: float
    west: float
    east: float


class OsmIngestRequest(BaseModel):
    session_id: str = Field(..., description="UUID of the target session")
    layer_name: str = Field(..., description="Human-readable layer name, e.g. 'Buildings'")
    bbox: BoundingBox = Field(..., description="Bounding box of the fetched area")
    geojson_data: Dict[str, Any] = Field(..., description="GeoJSON FeatureCollection from Overpass")


class OsmIngestResponse(BaseModel):
    asset_id: str
    status: str = "processing"
    message: str = "OSM data is being converted and will appear in your files shortly."


# ─── Endpoint ─────────────────────────────────────────────────────────────────

@router.post("/osm/ingest", response_model=OsmIngestResponse, status_code=202)
async def ingest_osm_layer(
    req: OsmIngestRequest,
    user: User = Depends(get_current_user),
):
    """Accept GeoJSON from the OSM Explorer and dispatch a background task
    to convert it to GeoParquet and register as an Asset in the user's session.
    """
    # 1. Validate session ownership
    session_uuid = UUID(req.session_id)

    async with database_service.get_session_maker() as db:
        stmt = select(Session).where(
            Session.id == session_uuid,
            Session.deleted_at.is_(None),
        )
        result = await db.execute(stmt)
        session_row = result.scalars().first()

        if not session_row or session_row.user_id != user.id:
            raise HTTPException(status_code=403, detail="Session not found or not owned by user")

        # 2. Validate GeoJSON
        features = req.geojson_data.get("features", [])
        if not features:
            raise HTTPException(status_code=400, detail="GeoJSON contains no features")

        # 3. Check storage quota (estimate: ~50 bytes per feature for parquet)
        estimated_size = len(features) * 50
        try:
            await asset_service.enforce_quota(db, user.id, extra_bytes=estimated_size)
        except HTTPException:
            raise

        # Extract geometry types for proper frontend rendering
        geometry_types = list({
            f.get("geometry", {}).get("type")
            for f in features if isinstance(f, dict) and isinstance(f.get("geometry"), dict)
        })
        geometry_types = [g for g in geometry_types if g]

        # 4. Create Asset in PENDING_INGEST state
        asset_name = await asset_service.ensure_unique_name(db, session_uuid, req.layer_name)
        asset = Asset(
            user_id=user.id,
            session_id=session_uuid,
            kind=AssetKind.VECTOR,
            name=asset_name,
            status=AssetStatus.PENDING_INGEST,
            asset_role="standalone",
            metadata_={
                "source": "osm_ingest",
                "layer_name": req.layer_name,
                "bbox": req.bbox.model_dump(),
                "bounds_wgs84": [req.bbox.west, req.bbox.south, req.bbox.east, req.bbox.north],
                "feature_count_estimate": len(features),
                "geometry_types": geometry_types,
            },
        )
        db.add(asset)
        await db.flush()  # Get the asset ID

        asset_id_str = str(asset.id)
        await db.commit()

    # 5. Dispatch Celery task
    from app.core.celery.tasks.osm_ingest import ingest_osm_layer_task

    geojson_str = json.dumps(req.geojson_data)
    ingest_osm_layer_task.delay(
        asset_id=asset_id_str,
        session_id=req.session_id,
        user_id=str(user.id),
        geojson_str=geojson_str,
        layer_name=req.layer_name,
    )

    logger.info(
        f"[OSM Ingest] Dispatched task for asset={asset_id_str} "
        f"layer={req.layer_name} features={len(features)}"
    )

    return OsmIngestResponse(
        asset_id=asset_id_str,
        status="processing",
        message=f"'{req.layer_name}' ({len(features)} features) is being processed. "
                f"It will appear in your files shortly.",
    )
