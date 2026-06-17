"""Core GIS System Tasks - Automated processing logic."""

from app.core.agents.tools.asset_access import resolve_asset
from app.core.logging import logger
from app.sdk import context
from app.sdk import db as sdk_db
from app.constants.assets import AssetKind
from app.utils.files import get_current_workspace
from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.sdk import AssetID
from app.services.gis.containers import preprocess_container_asset
from app.services.gis.raster import preprocess_raster_asset
from app.services.gis.vector import preprocess_vector_asset


def _report_phase(message: str, percent: float | None = None) -> None:
    if context.is_initialized():
        context.report_progress(str(message or "").strip() or "Working...", percent=percent)


@internal_tool(is_background=False, expose_to_agent=False, type="discovery")
async def scout_asset(session_id: str, asset_id: AssetID):
    """Fetch or trigger metadata discovery for an asset.
    
    Returns the asset's schema, CRS, and spatial bounds if available.
    If not yet available, triggers a background discovery process.
    """
    from app.services.assets.service import asset_service
    from app.core.celery.tasks.assets import scout_asset_task
    from app.services.database import database_service
    from app.models.files import AssetStatus

    # 1. Check if metadata already exists
    asset = resolve_asset(asset_id)
    if asset and asset.metadata:
        return ToolResult(
            message="Metadata retrieved successfully.",
            payload={"asset_id": str(asset_id), "metadata": asset.metadata},
        )

    status = asset.status if asset else None
    if status in [AssetStatus.PENDING_INGEST.value, AssetStatus.SCOUTING.value, AssetStatus.PROCESSING.value]:
        return ToolResult(
            message="Asset metadata is currently being calculated in the background. Please try again in a few seconds.",
            payload={"asset_id": str(asset_id), "status": status},
        )

    # 2. If missing, trigger the ingest verifier Ghost Task
    logger.info(f"scout_asset: Metadata missing for {asset_id}. Triggering ingest verification GhostTask.")
    scout_asset_task.delay(str(asset_id))

    # 3. Update status to PENDING_INGEST only if still in upload flow
    if status == AssetStatus.UPLOADING.value:
        async with database_service.get_session_maker() as db:
            await asset_service.update_status(str(asset_id), AssetStatus.PENDING_INGEST, db)

    return ToolResult(
        message="Asset metadata is currently being calculated in the background. Please try again in a few seconds.",
        payload={"asset_id": str(asset_id), "status": AssetStatus.PENDING_INGEST.value},
    )


def _download_uploaded_sidecars(asset, primary_path):
    """Download sidecar AssetFiles to sit alongside the primary local file.

    Uploaded sidecars (e.g. .pgw world files) are stored in GCS under UUID-based
    keys that can't be derived from the local filename. We look them up from the
    asset's file records and download each one next to the primary file so GDAL
    can autodetect them (e.g. test_geo.pgw beside test_geo.png).
    """
    from app.core.config import settings
    from app.services.storage.factory import get_storage_provider
    from app.utils.file_handling import get_sidecar_download_path

    sidecar_files = [f for f in asset.files if f.purpose == "sidecar" and f.is_active and f.storage_path]
    if not sidecar_files:
        return

    from app.utils.general import run_async

    storage_provider = get_storage_provider()
    bucket = settings.storage.gcs_bucket

    for sidecar in sidecar_files:
        local_sidecar = get_sidecar_download_path(primary_path, sidecar.filename)
        if local_sidecar.exists():
            continue
        try:
            run_async(storage_provider.download_file_to_path(bucket, sidecar.storage_path, str(local_sidecar)))
            logger.info(f"preprocess_asset: downloaded sidecar {sidecar.storage_path} → {local_sidecar.name}")
        except Exception as e:
            logger.warning(f"preprocess_asset: failed to download sidecar {sidecar.storage_path}: {e}")


@internal_tool(is_background=True, expose_to_agent=False, type="workflow")
def preprocess_asset(session_id: str, filename: str, asset_id: AssetID):
    """Universal Pre-processing Task: Optimization + Visualization.

    This task performs heavy format conversion (COG for rasters, GeoParquet/PMTiles
    for vectors). Metadata scouting is handled by the API before dispatching
    this task to ensure correct hardware sizing.
    """
    logger.info(f"Starting SYSTEM TASK: preprocess_asset for asset {asset_id}")

    try:
        # 1. Idempotency guard & Fact Acquisition
        asset = resolve_asset(asset_id)
        if not asset:
            raise ValueError(f"Asset {asset_id} not found in DB")

        if asset.status == "ready":
            logger.info(f"Asset {asset_id} already preprocessed and ready — skipping")
            return ToolResult(message="Already preprocessed", payload={"asset_id": asset_id})

        # 2. Local Acquisition (One-time download)
        _report_phase("Getting your file ready...", 5)
        file_path = asset.local_path()
        session_dir = get_current_workspace(session_id)

        # Download uploaded sidecars (e.g. .pgw world file for PNG/JPEG) using
        # their actual GCS keys from the DB. _download_file_with_sidecars can't
        # do this because it derives keys from local filenames, which don't match
        # the UUID-based GCS keys assigned at upload time.
        _download_uploaded_sidecars(asset, file_path)

        # Structured containers are modeled as kind="other" parents, so route them
        # by explicit container metadata before falling back to vector/raster kind logic.
        source_container_type = str((asset.metadata or {}).get("container_type") or "").lower()

        # We use the kind discovered by the scouter
        kind = asset.kind

        # 3. Heavy GIS Optimization
        artifacts = []
        assigned_crs = (asset.metadata or {}).get("crs_override")

        if source_container_type:
            _report_phase("Inspecting your data package...", 10)
            container_result = preprocess_container_asset(
                file_path=file_path,
                optimized_dir=session_dir,
                parent_asset_id=asset_id,
                parent_name=asset.name or filename,
                container_type=source_container_type,
                report_progress=context.report_progress,
            )

            _report_phase("Saving your results...", 98)
            from app.services.assets.semantics import ASSET_ROLE_CONTAINER
            sdk_db.update_asset(
                asset_id,
                {
                    "asset_role": ASSET_ROLE_CONTAINER,
                    "metadata_": container_result.parent_metadata,
                },
            )
            artifacts.extend(container_result.artifacts)

        elif kind == AssetKind.RASTER:
            # RASTER FLOW: COG Conversion
            _report_phase("Preparing your image data...", 10)
            raster_result = preprocess_raster_asset(
                file_path=file_path,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=asset.name or filename,
                source_crs_override=assigned_crs,
                report_progress=context.report_progress,
            )

            _report_phase("Saving your results...", 98)
            artifacts.extend(raster_result.artifacts)

        elif kind == AssetKind.VECTOR:
            # VECTOR FLOW: GeoParquet + PMTiles
            if assigned_crs:
                _report_phase("Applying your map settings...", 10)
            else:
                _report_phase("Preparing your dataset...", 10)

            vector_result = preprocess_vector_asset(
                file_path=file_path,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=filename,
                asset_display_name=asset.name,
                source_crs_override=assigned_crs,
                pmtiles_dir=session_dir,
                report_progress=context.report_progress,
            )

            _report_phase("Saving your results...", 98)

            from app.services.assets.semantics import ASSET_ROLE_STANDALONE
            sdk_db.update_asset(asset_id, {"asset_role": ASSET_ROLE_STANDALONE})
            artifacts.extend(vector_result.artifacts)

        else:
            logger.info(f"Asset {asset_id}: Kind {kind} does not require heavy processing")

        _report_phase("Your file is ready.", 100)
        return ToolResult(message="Your file is ready.", payload={"asset_id": asset_id}, artifacts=artifacts)

    except MemoryError:
        raise  # Let the worker's MemoryError handler catch this for OOM auto-escalation
    except Exception as e:
        failure_code = getattr(e, "failure_code", None)
        if failure_code == "DATA_VALIDATION":
            logger.warning(f"Preprocessing validation failed: {e}")
            return ToolResult(
                message=str(e),
                status="FAILURE",
                failure_code="DATA_VALIDATION",
                error_details={"user_message": str(e)},
            )

        logger.error(f"Preprocessing failed: {e}", exc_info=True)
        return ToolResult(
            message=f"Preprocessing failed: {str(e)}",
            status="FAILURE",
            failure_code="PREPROCESS_FAILED",
            error_details={"user_message": "Preprocessing failed. Please try again or contact support."},
        )
