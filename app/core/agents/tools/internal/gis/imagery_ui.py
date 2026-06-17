"""Internal Tool for UI-triggered Imagery ingestion (Landsat/Sentinel).

This tool replaces the old direct Celery task. It downloads imagery from S3,
then delegates to the canonical ``preprocess_raster_asset`` pipeline for
COG conversion, metadata extraction (bounds, CRS, bands), and SDK artifact
registration.

Architecture alignment:
- Task tracking: via TaskDispatcher (caller)
- COG + metadata: via ``app.services.gis.raster.pipeline.preprocess_raster_asset``
- Registration: via SDK ToolResult artifacts
"""

import asyncio
import os
import re

from pathlib import Path
from uuid import UUID

from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.core.logging import logger
from app.sdk import runtime as sdk_runtime

@internal_tool(
    is_background=True,
    expose_to_agent=False,
    display_name="Imagery UI Ingest",
)
def imagery_ui_ingest(
    product_name: str,
    dataset: str,
    provider: str,
    node_path: str,
    tracking_asset_id: str,
    band_name: str | None = None,
) -> ToolResult:
    """Download AWS imagery (Landsat/Sentinel), validate/convert to COG, and return artifact."""
    logger.info(
        f"[Imagery Ingest Tool] Starting: provider={provider} product={product_name} "
        f"tracking_asset={tracking_asset_id}"
    )

    async def _update_status(msg: str, percent: float):
        # 1. Update SDK progress (Task progress)
        if sdk_runtime.context.is_initialized():
            sdk_runtime.context.report_progress(msg, percent=percent)

        # 2. Update Asset ingest_status (For backward compatibility with the frontend)
        from app.services.database import database_service
        from app.models.files import Asset
        from app.utils.task_messages import publish_asset_state
        try:
            async with database_service.get_session_maker() as db:
                asset = await db.get(Asset, UUID(tracking_asset_id))
                if asset:
                    asset.metadata_ = {**(asset.metadata_ or {}), "ingest_status": msg}
                    await db.commit()
                    await db.refresh(asset)
                    await publish_asset_state(asset)
        except Exception as e:
            logger.warning(f"[Imagery Ingest Tool] Failed to update asset status: {e}")

    async def _run():
        if provider != "aws":
            raise ValueError(f"Unsupported imagery provider: {provider}")
        if not node_path:
            raise ValueError("Missing S3 key (node_path)")

        import boto3
        from botocore import UNSIGNED
        from botocore.config import Config
        from botocore.exceptions import ClientError

        s3_key = node_path
        dataset_lc = (dataset or "").lower()
        is_sentinel = ("sentinel" in dataset_lc) or s3_key.startswith(
            ("sentinel-s2-l2a-cogs/", "sentinel-s2-l2a/", "sentinel-s2-c1-l2a/")
        )

        if is_sentinel:
            s3_bucket = "sentinel-cogs"
            request_payer = None
            await _update_status("Downloading from Sentinel-2 S3 bucket...", 10)
        else:
            s3_bucket = "usgs-landsat"
            request_payer = "requester"
            await _update_status("Downloading from Landsat S3 bucket (Requester Pays)...", 10)

        if is_sentinel:
            # Sentinel COGs are public; unsigned requests avoid IAM policy restrictions.
            s3 = boto3.client(
                's3',
                region_name=os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
                config=Config(signature_version=UNSIGNED, retries={'max_attempts': 3, 'mode': 'standard'})
            )
        else:
            s3 = boto3.client(
                's3',
                region_name=os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
                aws_access_key_id=os.environ.get('AWS_ACCESS_KEY_ID'),
                aws_secret_access_key=os.environ.get('AWS_SECRET_ACCESS_KEY'),
                config=Config(retries={'max_attempts': 3, 'mode': 'standard'})
            )

        # Get task workspace directory (same pattern as overture_ui)
        from app.utils.files import get_current_workspace
        session_id = str(sdk_runtime.context.session_id) if sdk_runtime.context.is_initialized() else None
        work_dir = get_current_workspace(session_id)

        # Download to a local file in the work_dir
        import uuid as _uuid_lib
        tmp_path = work_dir / f"download_{_uuid_lib.uuid4().hex}.tif"

        try:
            async def _download_with_optional_request_payer():
                download_kwargs = {
                    "Bucket": s3_bucket,
                    "Key": s3_key,
                    "Filename": str(tmp_path),
                }
                if request_payer:
                    download_kwargs["ExtraArgs"] = {"RequestPayer": request_payer}

                try:
                    await asyncio.to_thread(s3.download_file, **download_kwargs)
                except ClientError as err:
                    code = str(err.response.get("Error", {}).get("Code", ""))
                    if is_sentinel and request_payer is None and code in {"403", "AccessDenied", "Forbidden"}:
                        logger.warning("[Imagery Ingest Tool] Sentinel download got 403; retrying with requester")
                        download_kwargs["ExtraArgs"] = {"RequestPayer": "requester"}
                        await asyncio.to_thread(s3.download_file, **download_kwargs)
                    else:
                        raise

            await _download_with_optional_request_payer()
            await _update_status("Processing imagery through raster pipeline...", 50)

            # ═══════════════════════════════════════════════════════════════
            # Delegate to the canonical raster preprocessing pipeline.
            # This handles: COG validation/conversion + full metadata
            # extraction (bounds_wgs84, CRS, bands, raster_facts, etc.)
            # ═══════════════════════════════════════════════════════════════
            from app.services.gis.raster.pipeline import preprocess_raster_asset

            display_name = band_name or product_name

            def _preprocess():
                return preprocess_raster_asset(
                    file_path=tmp_path,
                    optimized_dir=work_dir,
                    root_asset_id=tracking_asset_id,
                    asset_name=display_name,
                    report_progress=lambda msg, pct: None,  # We manage progress ourselves
                )

            raster_result = await asyncio.to_thread(_preprocess)

            await _update_status("Registering your imagery...", 90)

            # Determine output filename (Sanitized)
            match = re.search(r"Nodes\(([^)]+)\)\s*$", node_path)
            original_filename = match.group(1) if match else f"{band_name or 'band'}.jp2"
            cog_filename = os.path.splitext(original_filename)[0].replace(" ", "_") + ".tif"

            # Enrich each artifact from the pipeline with provenance metadata
            # and the tracking asset ID so the SDK links it to the pre-created asset.
            provenance = {
                "source": "imagery_ingest",
                "product_name": product_name,
                "provider": provider,
                "dataset": dataset,
                "ingest_status": "Complete ✅",
            }

            for artifact in raster_result.artifacts:
                artifact["asset_id"] = tracking_asset_id
                artifact["filename"] = cog_filename
                artifact["asset_role"] = "standalone"
                artifact["container_asset_id"] = None
                # Merge provenance into the existing asset_metadata (which now
                # contains bounds_wgs84, raster_facts, etc. from the pipeline).
                existing_meta = artifact.get("asset_metadata") or {}
                existing_meta.update(provenance)
                artifact["asset_metadata"] = existing_meta

            logger.info(
                f"[Imagery Ingest Tool] ✅ Pipeline complete: {cog_filename} "
                f"(bounds={raster_result.artifact.asset_metadata.get('bounds_wgs84')})"
            )

            return ToolResult(
                artifacts=raster_result.artifacts,
                success=True,
                message=f"Successfully ingested imagery: {cog_filename}",
            )

        except Exception as e:
            await _update_status(f"Failed ❌: {str(e)}", 100)
            from app.services.database import database_service
            from app.models.files import Asset, AssetStatus
            try:
                async with database_service.get_session_maker() as db:
                    asset = await db.get(Asset, UUID(tracking_asset_id))
                    if asset:
                        asset.status = AssetStatus.FAILED
                        await db.commit()
            except Exception:
                pass
            raise

    # run_async allows running async code from a synchronous tool
    from app.utils.general import run_async
    return run_async(_run())
