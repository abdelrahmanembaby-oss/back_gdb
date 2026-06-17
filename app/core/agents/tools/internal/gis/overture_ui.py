"""Internal Tool for UI-triggered Overture Maps ingestion.

Uses a hybrid STAC + PyArrow approach for fast spatial queries:

1. STAC Catalog: Identifies exactly which Parquet files cover the
   requested bounding box (takes milliseconds, downloads ~1MB index).
2. PyArrow Dataset with S3FileSystem: Opens ONLY those specific files
   and uses Predicate Pushdown + HTTP Byte-Range Requests to read
   just the matching Row Groups — downloading kilobytes instead of
   hundreds of megabytes.

The extracted data is saved as GeoParquet, then processed via
preprocess_vector_asset (generating PMTiles + registering AssetFile via SDK).

This tool is NOT exposed to the AI Agent (expose_to_agent=False).
The AI Agent uses `overture_dataset` in background.py instead.
"""

import time
import uuid as uuid_mod
import tempfile
from pathlib import Path
from typing import Optional

from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.core.logging import logger
from app.sdk import runtime as sdk_runtime


OVERTURE_RELEASE = "2026-04-15.0"

# Maps theme → list of sub-types (Overture type names)
OVERTURE_THEME_TYPES = {
    "buildings":       ["building", "building_part"],
    "transportation":  ["segment", "connector"],
    "places":          ["place"],
    "base":            ["land", "land_use", "water", "infrastructure"],
    "divisions":       ["division", "division_area", "division_boundary"],
    "addresses":       ["address"],
}


@internal_tool(
    is_background=True,
    expose_to_agent=False,
    display_name="Overture UI Ingest",
)
def overture_ui_ingest(
    theme: str,
    save_name: str,
    bbox_west: float,
    bbox_south: float,
    bbox_east: float,
    bbox_north: float,
    max_features: int = 50000,
    tracking_asset_id: str = "",
):
    """Ingest Overture Maps features from a bounding box into a workspace asset.

    This tool is triggered by the UI "Use in GriidAi" button, not by the AI agent.
    It uses STAC+PyArrow for fast spatial queries and registers the result
    via the SDK (preprocess_vector_asset).

    Args:
        theme: Overture theme name (e.g. 'buildings', 'transportation').
        save_name: Display name for the output asset.
        bbox_west: Western boundary (min longitude).
        bbox_south: Southern boundary (min latitude).
        bbox_east: Eastern boundary (max longitude).
        bbox_north: Northern boundary (max latitude).
        max_features: Maximum features to return (default 50000).
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.dataset as ds
    import pyarrow.fs as fs
    import shapely
    import geopandas as gpd
    import uuid6
    from overturemaps.core import (
        _get_files_from_stac,
        type_theme_map,
        geoarrow_schema_adapter,
    )
    from overturemaps.models import BBox
    from app.services.gis.vector import preprocess_vector_asset
    from app.utils.files import get_current_workspace
    from app.utils.general import run_async

    def _report(msg, pct):
        if sdk_runtime.context and sdk_runtime.context.is_initialized():
            sdk_runtime.context.report_progress(msg, percent=pct)

    async def _update_status(msg: str, percent: float):
        """Update both task progress AND asset metadata (same as imagery_ui)."""
        _report(msg, percent)
        if not tracking_asset_id:
            return
        from app.services.database import database_service
        from app.models.files import Asset
        from app.utils.task_messages import publish_asset_state
        try:
            async with database_service.get_session_maker() as db:
                asset = await db.get(Asset, uuid_mod.UUID(tracking_asset_id))
                if asset:
                    asset.metadata_ = {
                        **(asset.metadata_ or {}), 
                        "ingest_status": msg,
                        "ingest_progress": percent,
                    }
                    await db.commit()
                    await db.refresh(asset)
                    await publish_asset_state(asset)
        except Exception as e:
            logger.warning(f"[Overture UI] Failed to update asset status: {e}")

    # Validate theme
    sub_types = OVERTURE_THEME_TYPES.get(theme)
    if not sub_types:
        valid = ", ".join(OVERTURE_THEME_TYPES.keys())
        return ToolResult(
            message=f"Unknown theme '{theme}'. Valid themes: {valid}",
            status="FAILURE",
        )

    try:
        session_id = sdk_runtime.get_session_id()

        logger.info(
            f"[Overture UI] Starting for theme={theme} "
            f"bbox=[{bbox_west},{bbox_south},{bbox_east},{bbox_north}]"
        )

        run_async(_update_status(f"Starting Overture {theme} download...", 5))

        bbox_obj = BBox(
            xmin=bbox_west, ymin=bbox_south,
            xmax=bbox_east, ymax=bbox_north,
        )

        # Build the bbox predicate for PyArrow row-group filtering
        filter_expr = (
            (pc.field("bbox", "xmin") < bbox_east)
            & (pc.field("bbox", "xmax") > bbox_west)
            & (pc.field("bbox", "ymin") < bbox_north)
            & (pc.field("bbox", "ymax") > bbox_south)
        )

        s3_fs = fs.S3FileSystem(
            anonymous=True,
            region="us-west-2",
            connect_timeout=10,
            request_timeout=30,
        )

        clip_box = shapely.box(bbox_west, bbox_south, bbox_east, bbox_north)

        # ═══════════════════════════════════════════════════════════════
        # STAC + PyArrow fetch logic (unchanged from original)
        # ═══════════════════════════════════════════════════════════════
        all_geometries = []
        all_props = []

        for idx, sub_type in enumerate(sub_types):
            pct = 10 + int((idx / len(sub_types)) * 50)
            _report(f"Fetching {sub_type}...", pct)

            try:
                t0 = time.time()

                # --- Step A: STAC index lookup (milliseconds) ---
                overture_theme = type_theme_map.get(sub_type, theme)
                logger.info(f"[Overture UI] STAC lookup for type={sub_type}...")
                file_paths = _get_files_from_stac(
                    overture_theme, sub_type, bbox_obj, OVERTURE_RELEASE
                )
                stac_time = time.time() - t0

                if file_paths is None or len(file_paths) == 0:
                    logger.info(
                        f"[Overture UI] STAC: 0 files for type={sub_type} "
                        f"({stac_time:.1f}s)"
                    )
                    continue

                logger.info(
                    f"[Overture UI] STAC: {len(file_paths)} file(s) for "
                    f"type={sub_type} ({stac_time:.1f}s)"
                )

                # --- Step B: PyArrow selective read (byte-range) ---
                t1 = time.time()
                dataset = ds.dataset(file_paths, filesystem=s3_fs)
                batches = dataset.to_batches(
                    filter=filter_expr,
                    use_threads=True,
                    batch_readahead=16,
                    fragment_readahead=4,
                )

                non_empty = [b for b in batches if b.num_rows > 0]
                if not non_empty:
                    logger.info(
                        f"[Overture UI] 0 features for type={sub_type} "
                        f"after predicate pushdown"
                    )
                    continue

                schema = geoarrow_schema_adapter(dataset.schema)
                table = pa.Table.from_batches(non_empty, schema=schema)
                row_count = len(table)
                read_time = time.time() - t1

                logger.info(
                    f"[Overture UI] PyArrow: {row_count} rows from "
                    f"type={sub_type} ({read_time:.1f}s)"
                )

                # --- Step C: Precise geometry-level clip ---
                geom_col = table.column("geometry")
                prop_columns = [
                    name for name in table.column_names
                    if name not in ("geometry", "bbox")
                ]

                clipped_count = 0
                for i in range(row_count):
                    wkb_bytes = geom_col[i].as_py()
                    if wkb_bytes is None:
                        continue
                    geom_shape = shapely.from_wkb(wkb_bytes)

                    if not geom_shape.intersects(clip_box):
                        continue

                    # ✂️ Exact clip: trim any geometry that extends beyond the bbox
                    geom_shape = geom_shape.intersection(clip_box)
                    if geom_shape.is_empty:
                        continue

                    clipped_count += 1

                    props = {"_source": "overture", "_theme": theme}
                    for col_name in prop_columns:
                        val = table.column(col_name)[i].as_py()
                        if val is None:
                            continue
                        if col_name == "names" and isinstance(val, dict):
                            props["name"] = val.get("primary") or str(val)
                        elif col_name == "categories" and isinstance(val, dict):
                            props["category"] = val.get("main") or str(val)
                        else:
                            props[col_name] = (
                                str(val) if isinstance(val, (dict, list)) else val
                            )

                    all_geometries.append(geom_shape)
                    all_props.append(props)

                    if len(all_geometries) >= max_features:
                        logger.warning(
                            f"[Overture UI] max_features={max_features} reached"
                        )
                        break

                logger.info(
                    f"[Overture UI] ✅ type={sub_type}: {clipped_count} features "
                    f"(from {row_count} raw rows, STAC {stac_time:.1f}s + read {read_time:.1f}s)"
                )

            except Exception as sub_err:
                logger.warning(
                    f"[Overture UI] Failed to query type={sub_type}: {sub_err}",
                    exc_info=True,
                )
                continue

        if not all_geometries:
            # Mark tracking asset as failed if no features found
            if tracking_asset_id:
                run_async(_update_status("No features found in area", 100))
                from app.services.database import database_service as _dbs
                from app.models.files import Asset as _Asset, AssetStatus as _AS
                try:
                    async def _mark_failed():
                        async with _dbs.get_session_maker() as db:
                            a = await db.get(_Asset, uuid_mod.UUID(tracking_asset_id))
                            if a:
                                a.status = _AS.FAILED
                                await db.commit()
                    run_async(_mark_failed())
                except Exception:
                    pass
            return ToolResult(
                message=f"No features found for theme='{theme}' in the selected area.",
                status="FAILURE",
            )

        # ═══════════════════════════════════════════════════════════════
        # Save + Register via SDK (replaces manual db.add + GCS upload)
        # ═══════════════════════════════════════════════════════════════
        run_async(_update_status("Downloading complete. Processing features...", 60))

        gdf = gpd.GeoDataFrame(all_props, geometry=all_geometries, crs="EPSG:4326")
        feature_count = len(gdf)

        logger.info(f"[Overture UI] {feature_count} features ready for asset registration")

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"overture_{theme}_{uuid6.uuid7()}.parquet"
        gdf.to_parquet(tmp_path)

        # Use the tracking asset ID (pre-created by API) so sync_artifacts
        # updates the existing asset instead of creating a new one.
        asset_id = tracking_asset_id or str(uuid6.uuid7())
        out_stem = Path(save_name).stem if save_name else f"{theme}_overture"

        run_async(_update_status("Uploading and registering asset...", 80))

        vector_result = preprocess_vector_asset(
            file_path=tmp_path,
            optimized_dir=session_dir,
            root_asset_id=asset_id,
            asset_name=out_stem,
            pmtiles_dir=session_dir,
            report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
        )

        # Enrich artifacts with provenance metadata (same as imagery_ui)
        provenance = {
            "source": "overture_ingest",
            "theme": theme,
            "ingest_status": "Complete ✅",
        }
        for artifact in vector_result.artifacts:
            if tracking_asset_id:
                artifact["asset_id"] = tracking_asset_id
            existing_meta = artifact.get("asset_metadata") or {}
            existing_meta.update(provenance)
            artifact["asset_metadata"] = existing_meta

        logger.info(f"[Overture UI] ✅ Asset registered via SDK: {asset_id}")

        return ToolResult(
            message=f"Downloaded {feature_count:,} {theme} features",
            payload={
                "output": out_stem,
                "feature_count": feature_count,
                "theme": theme,
                "release": OVERTURE_RELEASE,
            },
            artifacts=vector_result.artifacts,
        )

    except Exception as e:
        logger.error(f"[Overture UI] ❌ Failed: {e}", exc_info=True)
        # Mark tracking asset as failed (same as imagery_ui)
        if tracking_asset_id:
            run_async(_update_status(f"Failed ❌: {str(e)}", 100))
            from app.services.database import database_service as _dbs2
            from app.models.files import Asset as _Asset2, AssetStatus as _AS2
            try:
                async def _mark_failed_err():
                    async with _dbs2.get_session_maker() as db:
                        a = await db.get(_Asset2, uuid_mod.UUID(tracking_asset_id))
                        if a:
                            a.status = _AS2.FAILED
                            await db.commit()
                run_async(_mark_failed_err())
            except Exception:
                pass
        return ToolResult(message=f"Overture ingest failed: {e}", status="FAILURE")
