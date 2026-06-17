"""Celery task for ingesting Earth Explorer imagery.

Architecture:
  - Processing

The Container and HOST share /tmp via volume mount /tmp:/tmp:rw.
"""

import asyncio
import os
import re
from uuid import UUID

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.utils.general import run_async

# ── Main Celery Task ─────────────────────────────────────────────────────────

@celery_app.task(
    name="ingest_imagery_task",
    bind=True,
    autoretry_for=(IOError, ConnectionError, OSError),
    retry_backoff=True,
    max_retries=3,
)
def ingest_imagery_task(
    self,
    session_id: str,
    user_id: str,
    product_id: str,
    product_name: str,
    dataset: str,
    provider: str,
    mode: str,            # "full" | "band"
    node_path: str | None = None,
    band_name: str | None = None,
    tracking_asset_id: str | None = None,
):
    """Ingest AWS imagery, convert if needed, upload to GCS, then register the asset."""
    logger.info(
        f"[Imagery Ingest] Starting ingest pipeline: provider={provider} mode={mode} "
        f"product={product_name} tracking_asset={tracking_asset_id}"
    )

    async def _run():
        from app.core.config import settings
        from app.services.database import database_service
        from app.models.files import Asset, AssetFile, AssetStatus, AssetFileStatus
        from app.core.celery.tasks.assets import scout_asset_task
        from app.constants.assets import AssetKind
        from app.utils.task_messages import publish_asset_state

        async def _update_status(msg: str):
            if not tracking_asset_id:
                return
            try:
                async with database_service.get_session_maker() as db:
                    asset = await db.get(Asset, UUID(tracking_asset_id))
                    if asset:
                        asset.metadata_ = {**(asset.metadata_ or {}), "ingest_status": msg}
                        await db.commit()
                        await db.refresh(asset)
                        await publish_asset_state(asset)
            except Exception as e:
                logger.error(f"[Imagery Ingest] Failed to publish status '{msg}': {e}")

        bucket = settings.storage.gcs_bucket
        asset_id = tracking_asset_id

        # Determine output filename
        if mode == "band" and node_path:
            match = re.search(r"Nodes\(([^)]+)\)\s*$", node_path)
            original_filename = match.group(1) if match else f"{band_name or 'band'}.jp2"
        else:
            original_filename = f"{product_name}.zip"

        # COG output filename (always .tif)
        cog_filename = os.path.splitext(original_filename)[0] + ".tif"
        storage_path = f"sessions/{session_id}/assets/{asset_id}/{cog_filename}"

        # ── Step 1: Process Imagery (AWS S3 direct) ──
        if provider == "aws":
            if not node_path:
                raise ValueError("Missing S3 key for provider=aws")

            import boto3
            import tempfile
            from botocore import UNSIGNED
            from botocore.config import Config
            from botocore.exceptions import ClientError
            from rio_cogeo.cogeo import cog_translate, cog_validate
            from rio_cogeo.profiles import cog_profiles
            from google.cloud import storage as gcs_storage
            from google.oauth2 import service_account as sa_module

            s3_key = node_path
            dataset_lc = (dataset or "").lower()
            is_sentinel = ("sentinel" in dataset_lc) or s3_key.startswith(
                ("sentinel-s2-l2a-cogs/", "sentinel-s2-l2a/", "sentinel-s2-c1-l2a/")
            )

            if is_sentinel:
                s3_bucket = "sentinel-cogs"
                request_payer = None
                await _update_status("Downloading from Sentinel-2 S3 bucket...")
            else:
                s3_bucket = "usgs-landsat"
                request_payer = "requester"
                await _update_status("Downloading from Landsat S3 bucket (Requester Pays)...")
                if not s3_key.startswith("collection02/"):
                    logger.warning(
                        f"[Imagery Ingest] Landsat S3 key does not start with 'collection02/' — "
                        f"got: {s3_key[:80]}. Proceeding anyway."
                    )

            logger.info(
                f"[Imagery Ingest] Downloading from S3 bucket={s3_bucket} "
                f"request_payer={request_payer or 'none'} key={s3_key}"
            )

            sa_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "/app/griidai-backend-sa.json")
            gcp_project = os.environ.get("GCP_PROJECT_ID", "assetrx-slr")
            creds = sa_module.Credentials.from_service_account_file(
                sa_file,
                always_use_jwt_access=True,
            )
            gcs_client = gcs_storage.Client(credentials=creds, project=gcp_project)
            dest_bucket = gcs_client.bucket(bucket)
            dest_blob = dest_bucket.blob(storage_path)

            async def _upload_to_gcs_with_retries(local_path: str):
                max_attempts = 5
                for attempt in range(1, max_attempts + 1):
                    try:
                        # Recreate client/blob each attempt to recover from transient DNS/session issues.
                        attempt_creds = sa_module.Credentials.from_service_account_file(
                            sa_file,
                            always_use_jwt_access=True,
                        )
                        attempt_client = gcs_storage.Client(credentials=attempt_creds, project=gcp_project)
                        attempt_blob = attempt_client.bucket(bucket).blob(storage_path)
                        # Keep chunks moderate to reduce long socket writes on unstable links.
                        attempt_blob.chunk_size = 8 * 1024 * 1024
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                attempt_blob.upload_from_filename,
                                local_path,
                                timeout=600,
                            ),
                            timeout=900,
                        )
                        return
                    except Exception as upload_err:
                        err_text = str(upload_err)
                        transient_markers = (
                            "NameResolutionError",
                            "Failed to resolve",
                            "Temporary failure in name resolution",
                            "ConnectionError",
                            "Timeout",
                            "RetryError",
                        )
                        is_transient = any(marker in err_text for marker in transient_markers)
                        if (not is_transient) or attempt == max_attempts:
                            raise
                        backoff_seconds = attempt * 5
                        logger.warning(
                            f"[Imagery Ingest] GCS upload transient error (attempt {attempt}/{max_attempts}): "
                            f"{upload_err}. Retrying in {backoff_seconds}s..."
                        )
                        await asyncio.sleep(backoff_seconds)

            if is_sentinel:
                # Sentinel COGs are public; signed IAM requests can be denied by policy.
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

            # Download to a temp file
            with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as tmp:
                tmp_path = tmp.name

            try:
                async def _download_with_optional_request_payer():
                    download_kwargs = {
                        "Bucket": s3_bucket,
                        "Key": s3_key,
                        "Filename": tmp_path,
                    }
                    if request_payer:
                        download_kwargs["ExtraArgs"] = {"RequestPayer": request_payer}

                    try:
                        await asyncio.to_thread(s3.download_file, **download_kwargs)
                        return
                    except ClientError as err:
                        code = str(err.response.get("Error", {}).get("Code", ""))
                        # Some Sentinel mirrors are requester-pays depending on account/region policy.
                        should_retry_with_requester = (
                            is_sentinel
                            and request_payer is None
                            and code in {"403", "AccessDenied", "Forbidden"}
                        )
                        if not should_retry_with_requester:
                            raise

                        logger.warning(
                            "[Imagery Ingest] Sentinel download got 403; retrying with RequestPayer=requester"
                        )
                        download_kwargs["ExtraArgs"] = {"RequestPayer": "requester"}
                        await asyncio.to_thread(s3.download_file, **download_kwargs)

                await _download_with_optional_request_payer()
                logger.info(f"[Imagery Ingest] Download complete ({tmp_path}), checking COG validity...")

                # ── COG Detection ──────────────────────────────────────────────
                # Most Landsat/Sentinel COG assets are already valid COGs.
                # If already valid → upload directly (no re-translation needed).
                # If not valid (edge case) → convert first.
                def _check_cog():
                    is_valid, errors, _ = cog_validate(tmp_path, strict=False)
                    return is_valid, errors

                is_cog, cog_errors = await asyncio.to_thread(_check_cog)

                if is_cog:
                    logger.info(
                        f"[Imagery Ingest] File is already a valid COG — uploading directly to GCS "
                        f"(skipping re-translation to save time and cost)"
                    )
                    await _update_status("Just a few moments left")
                    await _upload_to_gcs_with_retries(tmp_path)
                    logger.info(f"[Imagery Ingest] Direct COG upload complete ✅")
                else:
                    logger.info(
                        f"[Imagery Ingest] File is NOT a valid COG "
                        f"(reasons: {cog_errors}) — converting to COG first..."
                    )
                    await _update_status("Converting to Cloud-Optimized GeoTIFF (COG)...")

                    with tempfile.NamedTemporaryFile(suffix="_cog.tif", delete=False) as tmp_cog:
                        cog_path = tmp_cog.name

                    try:
                        dst_profile = cog_profiles.get("deflate")

                        def _translate():
                            cog_translate(
                                tmp_path,
                                cog_path,
                                dst_profile,
                                config=dict(GDAL_NUM_THREADS="ALL_CPUS", GDAL_TIFF_INTERNAL_MASK=True),
                                in_memory=False,
                                quiet=True
                            )

                        await asyncio.to_thread(_translate)
                        logger.info(f"[Imagery Ingest] COG created at {cog_path}, uploading to GCS...")
                        await _update_status("Uploading COG to GriidAi storage...")
                        await _upload_to_gcs_with_retries(cog_path)
                        logger.info(f"[Imagery Ingest] COG conversion + upload complete ✅")
                    finally:
                        if os.path.exists(cog_path):
                            os.unlink(cog_path)

            except Exception as e:
                logger.error(f"[Imagery Ingest] AWS ingest failed: {e}")
                raise
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)

            logger.info(f"[Imagery Ingest] S3→GCS pipeline complete")

            # Size for database
            blob_dest = dest_bucket.blob(storage_path)
            blob_dest.reload()
            file_size = blob_dest.size or 0

            await _update_status("Copy complete, registering asset...")
        else:
            raise ValueError(f"Unsupported imagery provider for ingest: {provider}. Expected 'aws'.")

        logger.info(f"[Imagery Ingest] COG uploaded: {cog_filename} ({file_size / 1e6:.1f} MB)")

        # ── Step 4: Register AssetFile in database ──


        async with database_service.get_session_maker() as db:
            af = AssetFile(
                asset_id=UUID(asset_id),
                file_format="tif",
                purpose="original",
                filename=cog_filename,
                storage_path=storage_path,
                size_bytes=file_size,
                source="imagery_ingest_batch",
                status=AssetFileStatus.ACTIVE,
            )
            db.add(af)
            await db.commit()

        # ── Step 5: Dispatch scout for COG metadata discovery ──
        scout_asset_task.delay(asset_id)
        logger.info(f"[Imagery Ingest] ✅ Dispatched scout for asset={asset_id}")

    try:
        run_async(_run())
        logger.info(f"[Imagery Ingest] ✅ Complete for product={product_name}")
    except Exception as e:
        logger.error(f"[Imagery Ingest] ❌ Failed: {e}", exc_info=True)
        # Mark tracking asset as FAILED
        if tracking_asset_id:
            async def _mark_failed():
                from app.services.database import database_service
                from app.models.files import Asset, AssetStatus
                async with database_service.get_session_maker() as db:
                    asset = await db.get(Asset, UUID(tracking_asset_id))
                    if asset:
                        asset.status = AssetStatus.FAILED
                        asset.metadata_ = {**(asset.metadata_ or {}), "error": str(e)}
                        await db.commit()
            try:
                run_async(_mark_failed())
            except Exception:
                pass
        raise
