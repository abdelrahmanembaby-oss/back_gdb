"""Celery task for ingesting OSM GeoJSON data into the standard asset pipeline.

Uploads the raw GeoJSON to GCS as an 'original' file, then dispatches the
standard scout_asset_task which handles the full pipeline:
GeoJSON → Scouting → GeoParquet + PMTiles + metadata → READY
"""

import json
import os
import tempfile
from uuid import UUID

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.utils.general import run_async


@celery_app.task(
    name="ingest_osm_layer_task",
    bind=True,
    autoretry_for=(IOError, ConnectionError, OSError),
    retry_backoff=True,
    max_retries=3,
)
def ingest_osm_layer_task(
    self,
    asset_id: str,
    session_id: str,
    user_id: str,
    geojson_str: str,
    layer_name: str,
):
    """Upload OSM GeoJSON to GCS as an original file and dispatch scout_asset_task.

    The Asset starts in PENDING_INGEST state (created by the API endpoint).
    After uploading the GeoJSON and registering the AssetFile, we hand off
    to scout_asset_task which handles the full standard pipeline:
    GCS probe → scouting (kind/metadata) → preprocess_asset (GeoJSON → GeoParquet + PMTiles → READY)
    """
    logger.info(f"[OSM Ingest] Starting for asset={asset_id} layer={layer_name}")

    async def _run():
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider
        from app.services.database import database_service
        from app.models.files import Asset, AssetFile, AssetStatus, AssetFileStatus
        from app.services.assets.service import asset_service
        from app.core.celery.tasks.assets import scout_asset_task

        storage = get_storage_provider()
        bucket = settings.storage.gcs_bucket

        tmp_geojson = None

        try:
            # 1. Write GeoJSON to a temp file
            geojson_data = json.loads(geojson_str)
            feature_count = len(geojson_data.get("features", []))

            tmp_geojson = tempfile.NamedTemporaryFile(
                suffix=".geojson", delete=False, mode="w", encoding="utf-8"
            )
            tmp_geojson.write(geojson_str)
            tmp_geojson.close()

            file_size = os.path.getsize(tmp_geojson.name)
            safe_name = layer_name.lower().replace(" ", "_").replace("&", "and")
            filename = f"{safe_name}.geojson"

            logger.info(
                f"[OSM Ingest] Uploading {feature_count} features "
                f"({file_size / 1024:.1f} KB) to GCS for asset={asset_id}"
            )

            # 2. Upload raw GeoJSON to GCS under the standard asset path
            storage_path = f"sessions/{session_id}/assets/{asset_id}/{filename}"
            await storage.upload_file_from_path(tmp_geojson.name, bucket, storage_path)
            logger.info(f"[OSM Ingest] Uploaded to gs://{bucket}/{storage_path}")

            # 3. Register the AssetFile (purpose=original) so the scout/preprocessing
            #    pipeline can find and read it.
            #    Asset is already in PENDING_INGEST state (set by the API endpoint).
            async with database_service.get_session_maker() as db:
                asset = await db.get(Asset, UUID(asset_id))
                if not asset:
                    raise ValueError(f"Asset {asset_id} not found in DB")

                if asset.status != AssetStatus.PENDING_INGEST:
                    logger.warning(
                        f"[OSM Ingest] Asset {asset_id} is in unexpected "
                        f"state {asset.status}, expected PENDING_INGEST"
                    )

                asset_file = AssetFile(
                    asset_id=asset.id,
                    file_format="geojson",
                    purpose="original",
                    filename=filename,
                    storage_path=storage_path,
                    size_bytes=file_size,
                    source="osm_ingest",
                    status=AssetFileStatus.ACTIVE,
                )
                db.add(asset_file)
                await db.flush()
                await db.commit()

            logger.info(
                f"[OSM Ingest] AssetFile registered (PENDING_INGEST). "
                f"Dispatching scout pipeline for asset={asset_id}..."
            )

            # 4. Dispatch scout_asset_task — runs the FULL standard pipeline:
            #    GCS readability check → scouting (kind/metadata/CRS discovery)
            #    → preprocess_asset (GeoJSON → GeoParquet + PMTiles → READY)
            #
            #    We use scout_asset_task instead of dispatch_preprocess_if_needed
            #    because the asset hasn't been scouted yet (kind, CRS, etc. unknown).
            #    The scout task handles all of this automatically.
            scout_asset_task.delay(asset_id)
            logger.info(
                f"[OSM Ingest] ✅ scout_asset_task dispatched for asset={asset_id}"
            )

        except Exception as e:
            logger.error(
                f"[OSM Ingest] ❌ Failed for asset={asset_id}: {e}", exc_info=True
            )
            try:
                async with database_service.get_session_maker() as db:
                    await asset_service.update_status(
                        asset_id=UUID(asset_id),
                        status=AssetStatus.FAILED,
                        db=db,
                        metadata={"error": str(e)},
                    )
                    await db.commit()
            except Exception as cleanup_err:
                logger.error(
                    f"[OSM Ingest] Failed to mark asset as FAILED: {cleanup_err}"
                )
            raise

        finally:
            if tmp_geojson and os.path.exists(tmp_geojson.name):
                try:
                    os.unlink(tmp_geojson.name)
                except OSError:
                    pass

    try:
        run_async(_run())
    except Exception as e:
        logger.error(f"[OSM Ingest] Task failed for asset={asset_id}: {e}")
        raise
