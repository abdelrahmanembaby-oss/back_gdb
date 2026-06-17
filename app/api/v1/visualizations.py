import os
from fastapi import APIRouter, Depends, Query, HTTPException, Request, BackgroundTasks, Response
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from jose import jwt
from fastapi.security import HTTPBearer
from typing import Optional
from .session import get_session_by_id
from .auth import get_auth_session_id
from app.models.session import Session
from app.core.logging import logger
from app.schemas.visualizations import (
    COGResponse,
    DeleteMapConfigResponse,
    TileAccessResponse,
    UpdateMapConfigRequest,
)
from app.services.database import database_service
from app.schemas.visualizations import MapConfigResponse
from app.core.config import settings
from app.services.gis.vector.thematic import (
    build_normalized_value_expr,
    feature_state_value_expr,
    feature_state_visible_opacity,
)
from app.services.map_config_serializer import serialize_map_config_record
from app.utils.colors import get_colors

from app.services.duckdb_service import duckdb_service
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from uuid import UUID
from app.utils.raster_viz import build_render_contract, serialize_titiler_params

router = APIRouter()
security = HTTPBearer()


@router.get("/asset/{asset_id}/column/{column_name}")
async def get_asset_column_data(
    asset_id: UUID,
    column_name: str,
    map_type: str | None = Query(None, description="binned, gradient, categorical"),
    normalize_mode: str = Query("none", description="Normalization mode: none, divide, per_area, per_length"),
    normalize_by: str | None = Query(None, description="Column to divide by when normalize_mode=divide"),
    session: Session = Depends(get_session_by_id),
):
    """Fetch all values for a specific column from a vector asset.

    Optimized for large datasets:
    1. Uses DuckDB C++ engine to build the JSON dictionary.
    2. Bypasses Pydantic validation for raw speed.
    3. Returns raw JSON response.
    """
    session_id_str = str(session.id)
    try:
        read_func, _physical_id, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    try:
        from app.constants.assets import PRIMARY_FID

        target_meta = getattr(target_asset, "metadata_", None) or {}
        join_field = target_meta.get("join_field") or PRIMARY_FID
        geom_expr = duckdb_service.get_geometry_expression(target_meta)
        source_crs = target_meta.get("crs")
        bounds_wgs84 = target_meta.get("bounds_wgs84")

        normalize_mode = (normalize_mode or "none").lower()
        if normalize_mode not in {"none", "divide", "per_area", "per_length"}:
            raise HTTPException(status_code=400, detail="Invalid normalize_mode")

        map_type = (map_type or "").lower()
        wants_numeric = map_type in {"binned", "gradient"}
        if normalize_mode == "none":
            base_expr = f'TRY_CAST("{column_name}" AS DOUBLE)'
            if wants_numeric:
                value_expr = base_expr
                value_filter = f"{base_expr} IS NOT NULL"
            elif map_type == "categorical":
                value_expr = f'CAST("{column_name}" AS VARCHAR)'
                value_filter = f'"{column_name}" IS NOT NULL'
            else:
                value_expr = f'"{column_name}"'
                value_filter = f'"{column_name}" IS NOT NULL'
        else:
            try:
                value_expr, value_filter = build_normalized_value_expr(
                    column=column_name,
                    normalize_mode=normalize_mode,
                    normalize_by=normalize_by,
                    geom_expr=geom_expr,
                    source_crs=source_crs,
                    bounds_wgs84=bounds_wgs84,
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

        # 🚀 C++ Performance Path: Let DuckDB aggregate the dictionary directly to JSON.
        # This is significantly faster than fetching a DataFrame and looping in Python.
        query = f"""
            SELECT JSON_GROUP_OBJECT(
                CAST("{join_field}" AS VARCHAR), 
                {value_expr}
            ) FROM {read_func} WHERE {value_filter}
        """

        result = await duckdb_service.run(query, fetch="one")
        json_payload = result[0] if result and result[0] else "{}"

        # 🚀 Response Path: Return raw JSON string to bypass slow FastAPI/Pydantic serialization.
        return Response(
            content=json_payload,
            media_type="application/json",
            headers={
                "X-Join-Field": join_field,
                "X-Asset-ID": str(asset_id),
                "X-Normalize-Mode": normalize_mode,
                "X-Normalize-By": normalize_by or "",
                "Cache-Control": "public, max-age=300",  # 5 min cache
            },
        )
    except Exception as e:
        logger.error(f"Failed to extract column data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Data extraction failed: {str(e)}")


def _build_pmtiles_tile_url(pm_path: str) -> str:
    """Return the TileJSON URL for a PMTiles file, stripping bucket prefix."""
    # Remove the GCS bucket prefix to ensure go-pmtiles gets a relative path
    bucket_prefix = f"gs://{settings.storage.gcs_bucket}/"
    if pm_path.startswith(bucket_prefix):
        clean_path = pm_path[len(bucket_prefix):]
    elif pm_path.startswith("gs://"):
        parts = pm_path.split("/", 3)
        clean_path = parts[3] if len(parts) > 3 else pm_path
    else:
        clean_path = pm_path

    raw = clean_path.removesuffix(".pmtiles").removesuffix(".pmtile")
    parts = [quote(p) for p in raw.split("/")]
    return f"{settings.integrations.vector_tile_server_url.rstrip('/')}/{'/'.join(parts)}.json"


def _build_titiler_params(render_config: dict, *, bands: list[dict] | None = None) -> str:
    """Backward-compatible local wrapper for centralized raster viz serialization."""
    return serialize_titiler_params(render_config, bands=bands)


@router.get("/cog", response_model=COGResponse)
async def get_cog_url(
    background_tasks: BackgroundTasks,
    asset_id: UUID = Query(..., description="The unique ID of the asset"),
    session: Session = Depends(get_session_by_id),
):
    """Return a COG version of the file."""
    from app.models.files import Asset, AssetFile
    from sqlalchemy import select

    async with database_service.get_session_maker() as db:
        asset_stmt = (
            select(Asset)
            .where(Asset.id == asset_id, Asset.session_id == session.id, Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files))
        )
        asset_res = await db.execute(asset_stmt)
        found_asset = asset_res.scalars().first()
        if not found_asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        cog_asset_id = asset_id

    async with database_service.get_session_maker() as db:
        cog_stmt = (
            select(AssetFile)
            .where(AssetFile.asset_id == cog_asset_id, AssetFile.file_format == "cog", AssetFile.deleted_at.is_(None))
            .order_by(AssetFile.purpose)
        )
        cog_res = await db.execute(cog_stmt)
        cog_file = cog_res.scalars().first()

        if cog_file:
            return COGResponse(is_processing=False, asset_name=found_asset.name, file_path=cog_file.storage_path)

    if found_asset.status == "processing":
        return COGResponse(is_processing=True, asset_name=found_asset.name, file_path=None)

    raise HTTPException(status_code=400, detail="Asset is not a valid COG.")


@router.get("/tiles/access", response_model=TileAccessResponse)
async def get_tile_access(
    request: Request,
    asset_id: UUID = Query(..., description="The unique ID of the asset"),
    tile_type: str = Query(..., alias="type"),
    layer: str | None = Query(None),
    session: Session = Depends(get_session_by_id),
    auth_session_id: Optional[str] = Depends(get_auth_session_id),
):
    """Return a short-lived tile access token."""
    if tile_type not in {"cog", "pmtiles"}:
        raise HTTPException(status_code=400, detail="Invalid tile type")

    from app.models.files import Asset
    from sqlalchemy import select

    async with database_service.get_session_maker() as db:
        stmt = (
            select(Asset)
            .where(Asset.id == asset_id, Asset.session_id == session.id, Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files))
        )
        res = await db.execute(stmt)
        asset = res.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

    # --- UNIFIED RASTER METADATA CONSOLIDATION ---
    viz_metadata = {**(asset.metadata_ or {})}

    if tile_type == "cog":
        target_asset = asset

        from app.models.files import AssetFile, AssetFileStatus

        async with database_service.get_session_maker() as db_cog:
            cog_res = await db_cog.execute(
                select(AssetFile).where(
                    AssetFile.asset_id == target_asset.id,
                    AssetFile.file_format == "cog",
                    AssetFile.status == AssetFileStatus.ACTIVE,
                    AssetFile.deleted_at.is_(None),
                )
            )
            cog_file = cog_res.scalars().first()
            if not cog_file:
                raise HTTPException(status_code=409, detail="COG not ready")
            asset_path = cog_file.storage_path
        # Merge visuals from the raster asset.
        if target_asset.metadata_:
            root_meta = target_asset.metadata_
            if root_meta.get("raster_facts"):
                viz_metadata["raster_facts"] = root_meta.get("raster_facts")
            if root_meta.get("visuals"):
                viz_metadata["visuals"] = root_meta.get("visuals")

        # Merge file-level raster metadata from the actual COG.
        if target_asset.cog and target_asset.cog.metadata_:
            cog_meta = target_asset.cog.metadata_ or {}
            if cog_meta.get("file_facts"):
                viz_metadata["file_facts"] = cog_meta.get("file_facts")
            if cog_meta.get("bands") is not None:
                viz_metadata["bands"] = cog_meta.get("bands")
        # Ensure bounds are surfaced at the top level for frontend semantics
        if (asset.metadata_ or {}).get("bounds_wgs84"):
            viz_metadata["bounds_wgs84"] = (asset.metadata_ or {}).get("bounds_wgs84")
        elif (target_asset.metadata_ or {}).get("bounds_wgs84"):
            viz_metadata["bounds_wgs84"] = (target_asset.metadata_ or {}).get("bounds_wgs84")

        # Build TiTiler params on-the-fly from active raster metadata.
        viz_metadata.pop("definition", None)
        render_contract = build_render_contract(viz_metadata)
        titiler_params = _build_titiler_params(render_contract or {}, bands=viz_metadata.get("bands"))

    elif tile_type == "pmtiles":
        from app.services.gis.vector.tile_layer import resolve_tile_source_layer
        from app.services.gis.vector.metadata import resolve_render_geometry_type

        target_asset = asset
        pmtiles_file = target_asset.pmtiles
        asset_path = pmtiles_file.storage_path if pmtiles_file else None

        pm_meta = pmtiles_file.metadata_ if (pmtiles_file and pmtiles_file.metadata_) else {}
        updates = {
            "layer_name": pm_meta.get("layer_name") or str(target_asset.id),
            "minzoom": pm_meta.get("minzoom"),
            "maxzoom": pm_meta.get("maxzoom"),
            "center": pm_meta.get("center"),
            "bounds_wgs84": pm_meta.get("bounds_wgs84") or (asset.metadata_ or {}).get("bounds_wgs84"),
            "geometry_types": pm_meta.get("geometry_types")
            or (asset.metadata_ or {}).get("geometry_types")
            or [resolve_render_geometry_type(pm_meta, asset.metadata_, target_asset.metadata_)],
        }
        viz_metadata.update({k: v for k, v in updates.items() if v is not None})
        viz_metadata["tile_source_layer"] = resolve_tile_source_layer(
            pmtiles_file=pmtiles_file.model_dump() if pmtiles_file else None,
            pmtiles_meta=pm_meta,
            asset_id=str(target_asset.id),
        )

    if not asset_path:
        raise HTTPException(status_code=404, detail="Path not resolved")

    if tile_type == "cog":
        # 🚀 CLOUD RUN MIRROR: The external gateway (rtiles-origin) expects paths
        # without extensions and re-appends .tif by default. We strip them here
        # so both inline and external approaches use the same canonical encoded_path.
        clean_path = asset_path.removesuffix(".tif").removesuffix(".tiff").removesuffix(".cog")
        encoded_path = "/".join([quote(p) for p in clean_path.split("/")])

        if _inline_tiles_enabled:
            tile_base = f"{settings.app.api_base_url.rstrip('/')}{settings.app.api_v1_str}/visualizations/tiles/dev/{encoded_path}"
            tile_url = f"{tile_base}/tiles/WebMercatorQuad"
            return TileAccessResponse(
                token="inline-dev-token",
                url=tile_url,
                expires_at=None,
                metadata=viz_metadata,
                render_contract=render_contract,
                titiler_params=titiler_params,
                stats_url=tile_base,
                asset_role=asset.asset_role,
                root_asset_id=asset.root_asset_id,
                parent_asset_id=asset.parent_asset_id,
                container_asset_id=asset.container_asset_id,
            )

        if not settings.integrations.raster_tile_server_url:
            raise HTTPException(status_code=500, detail="RASTER_TILE_SERVER_URL missing")

        tile_base = f"{settings.integrations.raster_tile_server_url.rstrip('/')}/{encoded_path}"
        tile_url = f"{tile_base}/tiles/WebMercatorQuad"

        if settings.integrations.tile_auth_mode == "session":
            if not auth_session_id:
                raise HTTPException(status_code=401, detail="No active auth session")
            raster_token = auth_session_id
        else:
            raster_token = settings.integrations.external_raster_tile_server_key

        return TileAccessResponse(
            token=raster_token,
            url=tile_url,
            expires_at=None,
            metadata=viz_metadata,
            render_contract=render_contract,
            titiler_params=titiler_params,
            stats_url=tile_base,
            asset_role=asset.asset_role,
            root_asset_id=asset.root_asset_id,
            parent_asset_id=asset.parent_asset_id,
            container_asset_id=asset.container_asset_id,
        )

    elif tile_type == "pmtiles":
        # Local development fallback: when no vector tile server is explicitly
        # configured, let the browser read PMTiles directly from GCS via a
        # short-lived signed URL. Production keeps using the external gateway.
        raw_vtile_url = os.getenv("VECTOR_TILE_SERVER_URL", "").strip()
        if settings.is_development and not raw_vtile_url:
            import asyncio
            import datetime as _dt
            from app.services.storage.gcs import GCSStorageProvider

            gcs = GCSStorageProvider(settings.storage.gcp_project_id)
            signed_url = await asyncio.to_thread(
                gcs._build_signed_url,
                settings.storage.gcs_bucket,
                asset_path,
                version="v4",
                expiration=_dt.timedelta(hours=1),
                method="GET",
            )
            tile_url = f"pmtiles://{signed_url}"

            return TileAccessResponse(
                token="pmtiles-direct",
                url=tile_url,
                expires_at=None,
                metadata=viz_metadata,
                render_contract=viz_metadata.get("render_contract"),
                asset_role=asset.asset_role,
                root_asset_id=asset.root_asset_id,
                parent_asset_id=asset.parent_asset_id,
                container_asset_id=asset.container_asset_id,
            )

        if not settings.integrations.vector_tile_server_url:
            raise HTTPException(status_code=500, detail="VECTOR_TILE_SERVER_URL missing")
        tile_url = _build_pmtiles_tile_url(asset_path)

        if settings.integrations.tile_auth_mode == "session":
            if not auth_session_id:
                raise HTTPException(status_code=401, detail="No active auth session")
            vector_token = auth_session_id
        else:
            vector_token = settings.integrations.external_vector_tile_server_key

        return TileAccessResponse(
            token=vector_token,
            url=tile_url,
            expires_at=None,
            metadata=viz_metadata,
            render_contract=viz_metadata.get("render_contract"),
            asset_role=asset.asset_role,
            root_asset_id=asset.root_asset_id,
            parent_asset_id=asset.parent_asset_id,
            container_asset_id=asset.container_asset_id,
        )


# ---------------------------------------------------------------------------
# DEV-ONLY: inline raster tile endpoint (bypasses tileserver entirely)
# Set DEV_INLINE_RASTER_TILES=true in .env to activate.
# ---------------------------------------------------------------------------
_inline_tiles_enabled = bool(getattr(settings, "DEV_INLINE_RASTER_TILES", False))

if _inline_tiles_enabled:
    from titiler.core.factory import TilerFactory
    from rio_tiler.io import COGReader

    def _setup_gdal_env() -> None:
        from app.services.gis.raster.metadata import configure_gdal_gcs_auth as _auth

        _auth()
        for k, v in {
            "VSI_CACHE": "FALSE",
            "CPL_VSIL_CURL_NON_CACHED": "/vsigs/",
            "GDAL_HTTP_MULTIPLEX": "YES",
            "GDAL_HTTP_VERSION": "2",
            "CPL_VSIL_CURL_USE_HEAD": "NO",
        }.items():
            os.environ[k] = v

    # Run once at startup — env vars are process-global and never change.
    _setup_gdal_env()

    async def _dev_path_dependency(
        request: Request,
        url: str,
        api_key: str | None = Query(default=None),
    ) -> str:
        # Accept either tile-level api_key JWT or user Bearer token
        # Priority: Query param > X-API-Key header > Authorization header
        effective_key = api_key or request.headers.get("x-api-key")

        if effective_key:
            # DEV: literal token bypass
            if effective_key == "inline-dev-token":
                pass
            else:
                try:
                    jwt.decode(effective_key, settings.auth.tile_service_jwt_secret, algorithms=["HS256"])
                except Exception:
                    raise HTTPException(status_code=401, detail="Invalid api_key")
        else:
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                raise HTTPException(status_code=401, detail="Not authenticated")
            bearer_token = auth_header.removeprefix("Bearer ")
            try:
                jwt.decode(bearer_token, settings.auth.jwt_secret_key, algorithms=["HS256"])
            except Exception:
                raise HTTPException(status_code=401, detail="Invalid token")

        # 🚀 CLOUD RUN MIRROR: The external approach assumes files have extensions
        # but the {url:path} in the router prefix captures whatever is between /dev/ and /tiles/
        # and doesn't know about extensions. We re-append .tif as a default for physical assets.
        resolved_path = url
        if not resolved_path.endswith((".tif", ".tiff")):
            resolved_path += ".tif"

        return f"/vsigs/{settings.storage.gcs_bucket}/{resolved_path}"

    def _dev_cache_control_dependency(response: Response):
        response.headers["Cache-Control"] = "public, max-age=3600"

    _dev_tiler = TilerFactory(
        reader=COGReader,
        path_dependency=_dev_path_dependency,
    )
    router.include_router(
        _dev_tiler.router,
        prefix="/tiles/dev/{url:path}",
        include_in_schema=False,
        dependencies=[Depends(_dev_cache_control_dependency)],
    )


@router.get("/maps/configs", response_model=MapConfigResponse)
async def get_map_configs(
    asset_id: UUID = Query(..., description="The unique ID of the asset"),
    session: Session = Depends(get_session_by_id),
):
    """Get all map configurations for a given asset."""
    from app.models.visualization import MapConfig
    from app.models.files import Asset

    async with database_service.get_session_maker() as db:
        from sqlalchemy.orm import selectinload

        stmt_asset = select(Asset).where(
            Asset.id == asset_id, Asset.session_id == session.id, Asset.deleted_at.is_(None)
        )
        res_asset = await db.execute(stmt_asset)
        asset = res_asset.scalars().first()

        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        stmt = (
            select(MapConfig)
            .where(MapConfig.session_id == session.id, MapConfig.asset_id == asset_id, MapConfig.deleted_at.is_(None))
            .options(selectinload(MapConfig.asset))
            .order_by(MapConfig.created_at.desc())
        )
        result = await db.execute(stmt)
        configs = result.scalars().all()

    sanitized_configs = [serialize_map_config_record(c) for c in configs]

    return {"maps": sanitized_configs}


@router.get("/maps/all-configs", response_model=MapConfigResponse)
async def get_all_map_configs(session: Session = Depends(get_session_by_id)):
    """Get all map configurations for the session."""
    from app.models.visualization import MapConfig

    async with database_service.get_session_maker() as db:
        from sqlalchemy.orm import selectinload

        stmt = (
            select(MapConfig)
            .where(MapConfig.session_id == session.id, MapConfig.deleted_at.is_(None))
            .options(selectinload(MapConfig.asset))
            .order_by(MapConfig.created_at.desc())
        )
        result = await db.execute(stmt)
        configs = result.scalars().all()

    sanitized_configs = [serialize_map_config_record(c) for c in configs]

    return {"maps": sanitized_configs}


@router.get("/maps/config/{map_id}", response_model=MapConfigResponse)
async def get_map_config_by_id(
    map_id: UUID,
    session: Session = Depends(get_session_by_id),
):
    """Get a single map configuration by ID."""
    from app.models.visualization import MapConfig

    async with database_service.get_session_maker() as db:
        stmt = (
            select(MapConfig)
            .where(MapConfig.id == map_id, MapConfig.session_id == session.id, MapConfig.deleted_at.is_(None))
            .options(selectinload(MapConfig.asset))
        )
        result = await db.execute(stmt)
        config_obj = result.scalars().first()

        if not config_obj:
            raise HTTPException(status_code=404, detail="Map config not found")
        return {"maps": [serialize_map_config_record(config_obj)]}


@router.patch("/maps/config/{map_id}", response_model=MapConfigResponse)
async def update_map_config(
    map_id: UUID,
    payload: UpdateMapConfigRequest,
    session: Session = Depends(get_session_by_id),
):
    """Update map name, opacity, or color scheme synchronously. No background tasks."""
    from app.models.visualization import MapConfig

    async with database_service.get_session_maker() as db:
        stmt = (
            select(MapConfig)
            .where(
                MapConfig.id == map_id,
                MapConfig.session_id == session.id,
                MapConfig.deleted_at.is_(None),
            )
            .options(selectinload(MapConfig.asset))
        )
        result = await db.execute(stmt)
        config_obj = result.scalars().first()
        if not config_obj:
            raise HTTPException(status_code=404, detail="Map config not found")

        cfg = dict(config_obj.config)
        maplibre = dict(cfg.get("maplibre") or {})

        if payload.name is not None:
            cfg["name"] = payload.name
            config_obj.name = payload.name

        if payload.opacity is not None:
            cfg["opacity"] = payload.opacity
            layers = list(maplibre.get("layers") or [])
            for layer in layers:
                layer_type = layer.get("type")
                paint_obj = dict(layer.get("paint") or {})
                if layer_type == "fill":
                    paint_obj["fill-opacity"] = feature_state_visible_opacity(payload.opacity)
                elif layer_type == "line":
                    layer_id = (layer.get("id") or "").lower()
                    if "outline" not in layer_id:
                        paint_obj["line-opacity"] = feature_state_visible_opacity(payload.opacity)
                    else:
                        paint_obj["line-opacity"] = payload.opacity
                elif layer_type == "circle":
                    paint_obj["circle-opacity"] = feature_state_visible_opacity(payload.opacity)
                layer["paint"] = paint_obj
                layer["layout"] = dict(layer.get("layout") or {})
            maplibre["layers"] = layers

        if payload.color_scheme is not None:
            legend = dict(cfg.get("legend") or {})
            legend_type = legend.get("type", "binned")
            items = list(legend.get("items") or [])
            new_paint = None

            if legend_type == "binned" and items:
                n = len(items)
                new_colors = get_colors(payload.color_scheme, n)
                new_paint = ["step", feature_state_value_expr("binned"), new_colors[0]]
                for i, item in enumerate(items):
                    if i < len(items) - 1:
                        new_paint.extend(
                            [item["range"][1], new_colors[i + 1] if i + 1 < len(new_colors) else new_colors[-1]]
                        )
                new_items = [
                    {**item, "color": new_colors[i] if i < len(new_colors) else new_colors[-1]}
                    for i, item in enumerate(items)
                ]
                legend = {**legend, "items": new_items}

            elif legend_type == "gradient" and items:
                n = len(items)
                new_colors = get_colors(payload.color_scheme, n)
                new_paint = ["interpolate", ["linear"], feature_state_value_expr("gradient")]
                new_items = []
                for i, item in enumerate(items):
                    c = new_colors[i] if i < len(new_colors) else new_colors[-1]
                    new_paint.extend([item["value"], c])
                    new_items.append({**item, "color": c})
                legend = {**legend, "items": new_items}

            elif legend_type == "categorical" and items:
                n = len(items)
                new_colors = get_colors(payload.color_scheme, n, is_categorical=True)
                new_paint = ["match", feature_state_value_expr("categorical")]
                new_items = []
                for i, item in enumerate(items):
                    c = new_colors[i] if i < len(new_colors) else new_colors[-1]
                    new_paint.extend([str(item["label"]), c])
                    new_items.append({**item, "color": c})
                new_paint.append("#cccccc")
                legend = {**legend, "items": new_items}

            if new_paint is not None:
                cfg["color_scheme"] = payload.color_scheme
                cfg["legend"] = legend
                layers = list(maplibre.get("layers") or [])
                for layer in layers:
                    layer_type = layer.get("type")
                    layer_id = (layer.get("id") or "").lower()
                    paint_obj = dict(layer.get("paint") or {})
                    if layer_type == "fill":
                        paint_obj["fill-color"] = new_paint
                    elif layer_type == "line":
                        if "outline" not in layer_id:
                            paint_obj["line-color"] = new_paint
                    elif layer_type == "circle":
                        paint_obj["circle-color"] = new_paint
                    layer["paint"] = paint_obj
                    layer["layout"] = dict(layer.get("layout") or {})
                maplibre["layers"] = layers

        cfg["maplibre"] = maplibre
        config_obj.config = cfg

        db.add(config_obj)
        await db.commit()
        await db.refresh(config_obj)

        return {"maps": [serialize_map_config_record(config_obj)]}


@router.delete("/maps/config/{map_id}", response_model=DeleteMapConfigResponse)
async def delete_map_config(
    map_id: UUID,
    session: Session = Depends(get_session_by_id),
):
    """Soft-delete a map configuration."""
    from app.models.visualization import MapConfig

    async with database_service.get_session_maker() as db:
        stmt = select(MapConfig).where(
            MapConfig.id == map_id, MapConfig.session_id == session.id, MapConfig.deleted_at.is_(None)
        )
        result = await db.execute(stmt)
        config_obj = result.scalars().first()

        if not config_obj:
            raise HTTPException(status_code=404, detail="Map config not found")

        config_obj.deleted_at = datetime.now(timezone.utc)
        db.add(config_obj)
        await db.commit()

    return DeleteMapConfigResponse(message="Deleted successfully", deleted_id=map_id)
