"""Asset Service — public API surface for asset lifecycle management.

Scout logic lives in asset_scout.py.
Manifest sync logic lives in asset_manifest.py.
Status FSM lives in asset_fsm.py.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import UUID

import httpx
from sqlalchemy import select, func, and_, exists, or_
from sqlalchemy.orm import selectinload, aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.services.database import database_service
from app.models.files import Asset, AssetFile, AssetStatus, AssetFileStatus, Upload, UploadStatus
from app.constants.assets import AssetKind
from app.constants.formats import STRUCTURED_CONTAINER_FORMATS
from app.services.assets.semantics import ASSET_ROLE_CONTAINER
from app.services.gis.vector.metadata import merge_asset_metadata
from app.utils.asset_workflow import mark_catalog_handoff_metadata

# Re-export for callers that import ScoutReport from this module
from app.services.assets.scout import ScoutReport, perform_scout  # noqa: F401

from dataclasses import dataclass


def is_storage_countable_asset_file(asset_model, asset_file_model):
    """SQL predicate for files that should count toward storage usage.

    Count active processed data/viz files always.
    Count an active original file only when the asset has no active data/viz file yet.
    This keeps original-only assets billable without double-counting processed assets.
    """
    processed_file = aliased(AssetFile)
    processed_exists = exists(
        select(1).where(
            and_(
                processed_file.asset_id == asset_model.id,
                processed_file.deleted_at.is_(None),
                processed_file.status == AssetFileStatus.ACTIVE,
                processed_file.purpose.in_(["data", "viz"]),
            )
        )
    )

    return and_(
        asset_file_model.deleted_at.is_(None),
        asset_file_model.status == AssetFileStatus.ACTIVE,
        or_(
            asset_file_model.purpose.in_(["data", "viz"]),
            and_(
                asset_file_model.purpose == "original",
                ~processed_exists,
            ),
        ),
    )


@dataclass
class AssetFootprint:
    """Minimal physical/complexity footprint used for task auto-sizing."""
    size_bytes: int
    pixel_count: Optional[int]
    feature_count: Optional[int]
    file_format: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        """Return a serializable representation of the footprint."""
        return {
            "size_bytes": self.size_bytes,
            "pixel_count": self.pixel_count,
            "feature_count": self.feature_count,
            "file_format": self.file_format,
        }


def canonical_asset_rel_path(session_id: str, storage_path: str) -> str:
    """Return the workspace-relative path for an asset's primary file."""
    new_prefix = f"sessions/{session_id}/assets/"
    old_prefix = f"{session_id}/"
    if storage_path.startswith(new_prefix):
        return storage_path[len(new_prefix):]
    if storage_path.startswith(old_prefix):
        return storage_path[len(old_prefix):]
    return storage_path.rsplit("/", 1)[-1]


def build_asset_runtime_record(session_id: str, asset: Asset) -> Optional[dict[str, Any]]:
    """Build the minimal runtime record workers need to materialize an asset."""
    primary = asset.primary
    if not primary or not primary.storage_path:
        return None

    storage_path = str(primary.storage_path)
    return {
        "asset_id": str(asset.id),
        "filename": canonical_asset_rel_path(session_id, storage_path),
        "gcs_key": storage_path,
        "display_name": asset.name,
        "kind": asset.kind.value if hasattr(asset.kind, "value") else str(asset.kind),
        "file_format": primary.file_format,
        "metadata": dict(asset.metadata_ or {}),
    }


class AssetService:
    """Industrial service for managing Asset lifecycles."""

    @staticmethod
    def _resolve_batch_internal_api_base_url(settings: Any) -> str:
        api_url = (settings.app.internal_api_base_url or settings.app.api_base_url or "").strip()
        try:
            marker = Path("/app/.batch_internal_api_base_url")
            if marker.exists():
                marker_value = marker.read_text(encoding="utf-8").strip()
                if marker_value:
                    api_url = marker_value
        except Exception as exc:
            logger.warning("vector_preprocess_batch_api_url_marker_read_failed", error=str(exc))
        return api_url.rstrip("/")

    @staticmethod
    async def _verify_batch_internal_api_base_url(*, asset_id: str, api_url: str) -> None:
        if not api_url:
            raise RuntimeError("GCP Batch callback URL is empty. Set INTERNAL_API_BASE_URL before using Batch.")

        if "localhost" in api_url or "127.0.0.1" in api_url:
            raise RuntimeError(
                "GCP Batch callback URL points to localhost. Use a reachable HTTPS URL before using Batch."
            )

        health_url = f"{api_url}/health"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
                response = await client.get(health_url)
        except Exception as exc:
            logger.error(
                "vector_preprocess_batch_callback_url_unreachable",
                asset_id=asset_id,
                api_url=api_url,
                health_url=health_url,
                error=str(exc),
            )
            raise RuntimeError(f"GCP Batch callback URL is unreachable: {health_url}") from exc

        if response.status_code >= 400:
            logger.error(
                "vector_preprocess_batch_callback_url_unhealthy",
                asset_id=asset_id,
                api_url=api_url,
                health_url=health_url,
                status_code=response.status_code,
                response_text=response.text[:500],
            )
            raise RuntimeError(
                f"GCP Batch callback URL health check failed with HTTP {response.status_code}: {health_url}"
            )

        logger.info(
            "vector_preprocess_batch_callback_url_verified",
            asset_id=asset_id,
            api_url=api_url,
            status_code=response.status_code,
        )

    @staticmethod
    def _is_shapefile_primary(file: AssetFile) -> bool:
        return (file.file_format or "").lower() == "shapefile" or Path(file.filename).suffix.lower() == ".shp"

    @staticmethod
    def _to_vsi_path(bucket: str, storage_path: str) -> str:
        return f"/vsigs/{bucket}/{storage_path.lstrip('/')}"

    @staticmethod
    def _build_shapefile_component_map(asset: Asset, primary_file: AssetFile) -> dict[str, AssetFile]:
        """Return active same-stem Shapefile components keyed by logical extension."""
        from app.constants.formats import get_rule_for_extension
        from app.utils.file_handling import get_dataset_group_stem, get_logical_extension

        rule = get_rule_for_extension(".shp")
        primary_exts = {".shp"}
        if rule:
            primary_exts.update(ext.lower() for ext in rule.alternate_extensions)

        primary_stem = get_dataset_group_stem(primary_file.filename, primary_exts=primary_exts).lower()
        components: dict[str, AssetFile] = {}
        for file in asset.files or []:
            if file.deleted_at is not None or file.status != AssetFileStatus.ACTIVE:
                continue
            if file.purpose not in {"original", "sidecar"}:
                continue
            if get_dataset_group_stem(file.filename, primary_exts=primary_exts).lower() != primary_stem:
                continue
            components[get_logical_extension(file.filename)] = file
        return components

    @staticmethod
    def _probe_shapefile_vsi_components(vsi_paths: dict[str, str]) -> None:
        """Single-threaded GDAL VSI probe for Shapefile component visibility."""
        from osgeo import gdal
        from app.services.storage.gcs_auth import configure_gcs_auth

        configure_gcs_auth()
        gdal.SetConfigOption("SHAPE_RESTORE_SHX", "YES")

        for ext, vsi_path in vsi_paths.items():
            stat = gdal.VSIStatL(vsi_path)
            if stat is None:
                raise IOError(f"shapefile_component_vsi_not_ready: {ext} is not visible at {vsi_path}")
            size = getattr(stat, "size", None)
            if size is not None and size <= 0:
                raise IOError(f"shapefile_component_vsi_empty: {ext} has zero bytes at {vsi_path}")

            handle = gdal.VSIFOpenL(vsi_path, "rb")
            if handle is None:
                raise IOError(f"shapefile_component_vsi_not_readable: {ext} cannot be opened at {vsi_path}")
            try:
                gdal.VSIFReadL(1, 1, handle)
            finally:
                gdal.VSIFCloseL(handle)

    async def _probe_shapefile_bundle_readiness(
        self,
        *,
        asset: Asset,
        primary_file: AssetFile,
        bucket: str,
    ) -> None:
        """Verify all required Shapefile sidecars are committed and visible to GDAL."""
        from app.constants.formats import get_rule_for_extension
        from app.services.storage.factory import get_storage_provider

        components = self._build_shapefile_component_map(asset, primary_file)
        rule = get_rule_for_extension(".shp")
        required_exts = {".shp", ".shx", ".dbf"}
        if rule:
            required_exts.update(ext.lower() for ext in rule.required_extensions)

        missing_db = sorted(ext for ext in required_exts if ext not in components)
        if missing_db:
            raise IOError(
                "shapefile_bundle_incomplete: "
                f"asset={asset.id} missing_extensions={missing_db} "
                "required_extensions=['.shp', '.shx', '.dbf', '.prj']"
            )

        storage_provider = get_storage_provider()
        missing_gcs: list[str] = []
        for ext in sorted(required_exts):
            file = components[ext]
            if not file.storage_path:
                missing_gcs.append(f"{ext}:missing_storage_path")
                continue
            if not await storage_provider.file_exists(bucket, file.storage_path):
                missing_gcs.append(f"{ext}:{file.storage_path}")
        if missing_gcs:
            raise IOError(
                "shapefile_bundle_not_committed_to_gcs: "
                f"asset={asset.id} missing={missing_gcs}"
            )

        started_at = time.monotonic()

        async def _probe_component(ext: str) -> None:
            file = components[ext]
            if file.size_bytes is not None and file.size_bytes <= 0:
                raise IOError(
                    "shapefile_bundle_zero_byte: "
                    f"{ext} recorded as {file.size_bytes} bytes at gs://{bucket}/{file.storage_path}"
                )
            try:
                await storage_provider.download_file(bucket, file.storage_path, start=0, end=0)
            except FileNotFoundError as exc:
                raise IOError(
                    "shapefile_bundle_not_downloadable: "
                    f"{ext} missing at gs://{bucket}/{file.storage_path}"
                ) from exc
            except Exception as exc:
                raise IOError(
                    "shapefile_bundle_probe_failed: "
                    f"{ext} could not be byte-probed at gs://{bucket}/{file.storage_path}: {exc}"
                ) from exc

        await asyncio.gather(*(_probe_component(ext) for ext in sorted(required_exts)))

        logger.info(
            "AssetService: Shapefile bundle GCS readiness confirmed asset=%s components=%s probe=metadata+first_byte elapsed_ms=%.1f",
            asset.id,
            sorted(required_exts),
            (time.monotonic() - started_at) * 1000,
        )

    @staticmethod
    def _select_execution_file(files: List[AssetFile]) -> Optional[AssetFile]:
        """Pick the best available file for execution sizing.

        Prefer the processed data artifact the workers typically read, then the
        original upload, then any other live non-viz file, and finally any live
        file as a last resort.
        """
        if not files:
            return None

        live_files = [
            f for f in files
            if f.deleted_at is None and f.status == AssetFileStatus.ACTIVE
        ]
        if not live_files:
            return None

        for predicate in (
            lambda f: f.purpose == "data",
            lambda f: f.purpose == "original",
            lambda f: f.purpose != "viz",
            lambda f: True,
        ):
            match = next((f for f in live_files if predicate(f)), None)
            if match:
                return match

        return None

    async def _probe_asset_source_readiness(
        self,
        *,
        asset: Asset,
        cloud_uri: str,
        size_bytes: Optional[int],
    ) -> None:
        """Single-attempt GCS readability probe. Raises IOError if not readable.

        Celery's autoretry_for=(IOError,) with retry_backoff handles retrying — no inner loop needed.
        """
        from fastapi.concurrency import run_in_threadpool
        from app.utils.gis_metadata import extract_metadata

        logger.info("AssetService: Probing source readiness asset=%s kind=%s path=%s", asset.id, asset.kind, cloud_uri)
        try:
            metadata = await run_in_threadpool(extract_metadata, cloud_uri, asset.kind, size_bytes)
            metadata_error = metadata.get("error") if isinstance(metadata, dict) else None
            if metadata_error:
                if isinstance(metadata, dict) and metadata.get("permanent_error"):
                    raise ValueError(str(metadata_error))  # permanent — not retried by Celery
                raise IOError(str(metadata_error))  # transient — Celery retries with backoff
        except IOError:
            logger.warning("AssetService: Source not yet readable asset=%s path=%s", asset.id, cloud_uri)
            raise
        logger.info("AssetService: Source readiness confirmed asset=%s kind=%s", asset.id, asset.kind)

    async def _probe_storage_object_readiness(
        self,
        *,
        asset: Asset,
        bucket: str,
        storage_path: str,
    ) -> None:
        """Confirm an uploaded package exists without asking GDAL to open it."""
        from app.services.storage.factory import get_storage_provider

        storage_provider = get_storage_provider()
        try:
            await storage_provider.download_file(bucket, storage_path, start=0, end=0)
        except FileNotFoundError as exc:
            raise IOError(
                f"storage_object_not_ready: gs://{bucket}/{storage_path} is not available yet"
            ) from exc
        except Exception as exc:
            raise IOError(
                f"storage_object_probe_failed: gs://{bucket}/{storage_path} could not be byte-probed: {exc}"
            ) from exc
        logger.info("AssetService: Storage object readiness confirmed asset=%s path=%s", asset.id, storage_path)

    async def ensure_unique_name(self, db: AsyncSession, session_id: UUID, name: str) -> str:
        """Return a unique asset name within a session by suffixing duplicates.

        Example: "Roads" -> "Roads (1)" if "Roads" already exists.
        """
        base = (name or "Untitled Asset").strip() or "Untitled Asset"

        existing = await db.execute(
            select(Asset.name).where(
                Asset.session_id == session_id,
                Asset.deleted_at.is_(None),
                Asset.status != AssetStatus.FAILED,
            )
        )
        names = {row[0] for row in existing.all() if row[0]}
        if base not in names:
            return base

        i = 1
        while True:
            candidate = f"{base} ({i})"
            if candidate not in names:
                return candidate
            i += 1

    @staticmethod
    def build_asset_footprint(
        *,
        size_bytes: int,
        metadata: Optional[Dict[str, Any]] = None,
        file_format: Optional[str] = None,
    ) -> AssetFootprint:
        """Build a normalized sizing footprint from file size and known metadata."""
        metadata = metadata or {}
        pixel_count = None
        raster_facts = metadata.get("raster_facts") or {}
        if raster_facts.get("width") and raster_facts.get("height"):
            pixel_count = raster_facts["width"] * raster_facts["height"] * raster_facts.get("bands_count", 1)
        elif raster_facts:
            pixel_count = 0

        return AssetFootprint(
            size_bytes=int(size_bytes or 0),
            pixel_count=pixel_count,
            feature_count=metadata.get("feature_count"),
            file_format=file_format,
        )

    async def update_status(
        self,
        asset_id: UUID,
        status: AssetStatus,
        db: AsyncSession,
        metadata: Optional[Dict[Dict[str, Any]]] = None,
        blocking_issues: Optional[list[dict[str, Any]]] = None,
        skip_cache_clear: bool = False,
    ) -> Asset:
        """Centralized engine for all asset status transitions.

        Validates against the FSM before applying. Raises InvalidTransitionError
        for illegal moves. Merges metadata if provided.
        """
        from app.services.assets.fsm import validate_transition, InvalidTransitionError

        asset = await db.get(Asset, asset_id)
        if not asset:
            raise ValueError(f"Asset {asset_id} not found")

        old_status = asset.status
        try:
            validate_transition(old_status, status)
        except InvalidTransitionError:
            logger.error(
                f"AssetService: Illegal status transition blocked for {asset_id}: "
                f"{old_status} → {status}"
            )
            raise

        asset.status = status
        asset.updated_at = datetime.now(timezone.utc)

        if status == AssetStatus.ACTION_REQUIRED:
            metadata = mark_catalog_handoff_metadata(metadata or asset.metadata_ or {})

        if metadata is not None:
            from app.services.assets.semantics import normalize_asset_metadata
            merged = merge_asset_metadata(asset.metadata_, metadata, kind=asset.kind)
            asset.metadata_ = normalize_asset_metadata(merged)
        if blocking_issues is not None:
            asset.blocking_issues = blocking_issues or None

        db.add(asset)
        await db.flush()

        from app.utils.task_messages import publish_asset_state
        await publish_asset_state(asset)

        # Trigger storage update on terminal statuses that affect usage
        if status in [AssetStatus.READY, AssetStatus.FAILED, AssetStatus.CANCELLED, AssetStatus.ACTION_REQUIRED]:
            await self.publish_storage_update(asset.user_id)

        logger.info(f"AssetService: Status transition {asset_id}: {old_status} -> {status}")
        return asset

    async def publish_storage_update(self, user_id: UUID | str) -> None:
        """Broadcast a real-time storage usage update via SSE."""
        from app.events import publish_event, EventEnvelope, EventType

        await publish_event(EventEnvelope(
            event_type=EventType.STORAGE_UPDATED,
            data={"user_id": str(user_id)},
            user_id=str(user_id),
        ))
        logger.debug(f"AssetService: Published storage update for user {user_id}")

    async def assign_crs_and_resume(self, db: AsyncSession, asset_id: UUID, crs: str) -> Asset:
        """Persist a user-assigned CRS and resume the ingestion pipeline."""
        from app.services.gis.vector.crs import normalize_crs

        asset = await db.get(Asset, asset_id)
        if not asset or asset.deleted_at is not None:
            raise ValueError(f"Asset {asset_id} not found")

        normalized_crs = normalize_crs(crs)
        if not normalized_crs:
            raise ValueError(f"Invalid CRS: {crs}")

        metadata = dict(asset.metadata_ or {})
        metadata["crs_override"] = normalized_crs
        metadata = mark_catalog_handoff_metadata(metadata)
        metadata.pop("validation_error", None)
        metadata.pop("error_message", None)
        if asset.kind == AssetKind.RASTER:
            raster_facts = dict(metadata.get("raster_facts") or {})
            raster_facts["crs"] = normalized_crs
            metadata["raster_facts"] = raster_facts
        else:
            metadata["crs"] = normalized_crs

        try:
            await self.update_status(
                asset_id=asset.id,
                status=AssetStatus.PROCESSING,
                db=db,
                metadata=metadata,
                blocking_issues=[],
            )
            # Commit CRS override before dispatching preprocess.
            await db.commit()

            await self.dispatch_preprocess_if_needed(db, str(asset.id))

            return await db.get(Asset, asset.id)
        except Exception:
            await db.rollback()
            raise

    async def scout_asset_metadata(
        self,
        asset_id: str,
        apply_changes: bool = True,
        db: Optional[AsyncSession] = None,
    ) -> ScoutReport:
        """Perform lightweight metadata scouting from cloud URIs."""
        logger.info(f"AssetService: Scouting metadata for asset {asset_id} (apply_changes={apply_changes})")

        if db is None:
            async with database_service.get_session_maker() as new_db:
                return await perform_scout(new_db, asset_id, apply_changes, self.update_status)
        else:
            return await perform_scout(db, asset_id, apply_changes, self.update_status)

    async def verify_asset_ingest_readiness(
        self,
        asset_id: str,
        *,
        db: Optional[AsyncSession] = None,
    ) -> bool:
        """Verify the uploaded object is readable through the scout access path."""
        from app.core.config import settings

        async def _verify(active_db: AsyncSession) -> bool:
            asset_uuid = UUID(asset_id)
            stmt = (
                select(Asset)
                .where(Asset.id == asset_uuid, Asset.deleted_at.is_(None))
                .options(selectinload(Asset.files))
            )
            res = await active_db.execute(stmt)
            asset = res.scalars().first()

            if not asset:
                raise ValueError(f"Asset {asset_id} not found")

            if asset.status in [AssetStatus.READY, AssetStatus.PROCESSING, AssetStatus.ACTION_REQUIRED]:
                return False
            if asset.status in [AssetStatus.FAILED, AssetStatus.CANCELLED]:
                return False
            if asset.status not in [AssetStatus.PENDING_INGEST, AssetStatus.SCOUTING]:
                logger.info(f"AssetService: Skipping ingest verification for {asset_id} in state {asset.status}")
                return False

            primary_file = asset.original
            if not primary_file or not primary_file.storage_path:
                raise IOError(f"Asset {asset_id} has no original storage object to verify")

            bucket = settings.storage.gcs_bucket
            storage_path = primary_file.storage_path
            cloud_uri = f"gs://{bucket}/{storage_path}"
            source_format = (
                (primary_file.file_format or "")
                or (asset.metadata_ or {}).get("ingestion_type")
                or (asset.metadata_ or {}).get("file_format")
                or ""
            ).lower()
            if source_format in STRUCTURED_CONTAINER_FORMATS:
                await self._probe_storage_object_readiness(
                    asset=asset,
                    bucket=bucket,
                    storage_path=storage_path,
                )
            elif asset.kind == AssetKind.VECTOR and self._is_shapefile_primary(primary_file):
                await self._probe_shapefile_bundle_readiness(
                    asset=asset,
                    primary_file=primary_file,
                    bucket=bucket,
                )
            else:
                await self._probe_asset_source_readiness(
                    asset=asset,
                    cloud_uri=cloud_uri,
                    size_bytes=primary_file.size_bytes,
                )

            await self.update_status(
                asset_id=asset.id,
                status=AssetStatus.SCOUTING,
                db=active_db,
                blocking_issues=[],
            )
            await active_db.commit()
            logger.info(f"AssetService: Verified ingest readiness for asset {asset_id}")
            return True

        if db is None:
            async with database_service.get_session_maker() as new_db:
                return await _verify(new_db)
        return await _verify(db)

    async def dispatch_preprocess_if_needed(self, db: AsyncSession, asset_id: str) -> Optional[UUID]:
        """Check if an asset needs preprocessing and dispatch the task if it does."""
        from sqlalchemy import update
        from app.services.tasks.service import task_service
        from app.utils.task_messages import publish_asset_state

        asset_uuid = UUID(asset_id)
        stmt = select(Asset).where(Asset.id == asset_uuid, Asset.deleted_at.is_(None)).options(selectinload(Asset.files))
        res = await db.execute(stmt)
        asset = res.scalars().first()

        if not asset:
            return None

        if asset.status == AssetStatus.FAILED:
            await self.delete_asset_physically(str(asset.id))
            return None

        if asset.status != AssetStatus.PROCESSING:
            return None

        # Idempotency: Don't dispatch if already pending/processing
        from app.models.task import Task
        from app.constants.task_status import TaskStatus as TStatus
        task_stmt = select(Task).where(
            Task.session_id == asset.session_id,
            Task.name == "preprocess_asset",
            Task.status.in_([TStatus.PENDING.value, TStatus.PROGRESS.value]),
            Task.details.contains({"args": {"asset_id": str(asset.id)}}),
        )
        existing_task_res = await db.execute(task_stmt)
        if existing_task_res.scalars().first():
            return None

        af_stmt = select(AssetFile).where(
            AssetFile.asset_id == asset.id,
            AssetFile.purpose.in_(["original", "sidecar"]),
            AssetFile.status == AssetFileStatus.ACTIVE,
            AssetFile.deleted_at.is_(None),
        )
        af_res = await db.execute(af_stmt)
        original_files = af_res.scalars().all()
        is_container_child_crs_resume = (
            asset.asset_role == "container_child"
            and str((asset.metadata_ or {}).get("container_type") or "").lower() == "filegdb"
            and str((asset.metadata_ or {}).get("processing_error_code") or "") == "missing_crs"
            and bool((asset.metadata_ or {}).get("crs_override"))
        )
        if not original_files and not is_container_child_crs_resume:
            return None

        primary = (
            next((f for f in original_files if f.purpose == "original"), original_files[0])
            if original_files
            else asset.primary
        )
        if not primary:
            return None
        size_bytes = (
            sum(f.size_bytes or 0 for f in original_files)
            if original_files
            else int(primary.size_bytes or 0)
        )
        footprint = self.build_asset_footprint(
            size_bytes=size_bytes,
            metadata=asset.metadata_ or {},
            file_format=primary.file_format,
        )
        footprint_overrides = {str(asset.id): footprint.to_dict()}
        executor_override = None
        machine_type_override = None

        from app.core.config import settings
        from app.models.task import TaskExecutor

        configured_executor = settings.execution.vector_preprocess_executor
        is_vector_asset = str(asset.kind or "").lower() == AssetKind.VECTOR.value
        batch_min_bytes = max(0, int(settings.execution.vector_preprocess_batch_min_bytes or 0))
        if is_vector_asset and configured_executor:
            if configured_executor not in {TaskExecutor.CELERY.value, TaskExecutor.BATCH.value}:
                logger.warning(
                    "vector_preprocess_executor_invalid",
                    asset_id=str(asset.id),
                    configured_executor=configured_executor,
                    allowed=[TaskExecutor.CELERY.value, TaskExecutor.BATCH.value],
                )
            elif configured_executor == TaskExecutor.BATCH.value:
                logger.info(
                    "vector_preprocess_batch_disabled",
                    asset_id=str(asset.id),
                    filename=primary.filename,
                    size_bytes=size_bytes,
                    threshold_bytes=batch_min_bytes,
                    fallback_executor=TaskExecutor.CELERY.value,
                )
                executor_override = TaskExecutor.CELERY.value
            else:
                executor_override = configured_executor
                logger.info(
                    "vector_preprocess_executor_selected",
                    asset_id=str(asset.id),
                    filename=primary.filename,
                    executor=executor_override,
                    machine_type=machine_type_override,
                    size_bytes=size_bytes,
                    threshold_bytes=batch_min_bytes,
                )

        logger.info(f"[AssetService] Dispatching 'preprocess_asset' for {primary.filename} (Footprint Hoisted)")
        task_id_str = await task_service.dispatch_root_task(
            name="preprocess_asset",
            session_id=str(asset.session_id),
            user_id=asset.user_id,
            description=f"Preprocessing of {primary.filename}",
            args={
                "filename": primary.filename,
                "asset_id": str(asset.id),
            },
            footprint_overrides=footprint_overrides,
            executor_type=executor_override,
            machine_type=machine_type_override,
        )

        task_uuid = UUID(task_id_str)
        await db.execute(
            update(Asset)
            .where(Asset.id == asset.id)
            .values(
                created_by_task_id=task_uuid,
                updated_at=datetime.now(timezone.utc),
                metadata_=merge_asset_metadata(
                    asset.metadata_,
                    {},
                    kind=asset.kind,
                ),
            )
        )
        await db.refresh(asset)
        asset.created_by_task_id = task_uuid
        asset.updated_at = datetime.now(timezone.utc)
        asset.metadata_ = merge_asset_metadata(
            asset.metadata_,
            {},
            kind=asset.kind,
        )
        await publish_asset_state(asset)
        await db.commit()
        return task_uuid

    async def sync_results(
        self,
        session_id: str,
        user_id: UUID,
        artifacts: list[dict],
        task_id: Optional[UUID] = None,
    ) -> List[tuple[Asset, bool]]:
        """Synchronize tool-generated artifact results with the data catalog."""
        from app.services.assets.manifest import sync_artifacts

        return await sync_artifacts(
            session_id=session_id,
            user_id=user_id,
            artifacts=artifacts,
            task_id=task_id,
        )

    async def consume_and_clear_originals(
        self,
        db: AsyncSession,
        *,
        root_asset_id: UUID,
        task_id: UUID,
    ) -> int:
        """Purge original uploads (and sidecars) after successful preprocess.

        Centralized "Consume and Clear" policy: only applies when the task
        actually produced derived outputs (data/viz) tied to the task_id.
        """
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider

        produced_stmt = select(AssetFile.id).where(
            AssetFile.created_by_task_id == task_id,
            AssetFile.purpose.in_(["data", "viz"]),
        ).limit(1)
        produced_res = await db.execute(produced_stmt)
        if produced_res.scalar() is None:
            return 0

        originals_stmt = select(AssetFile).where(
            AssetFile.asset_id == root_asset_id,
            AssetFile.purpose.in_(["original", "sidecar"]),
            AssetFile.deleted_at.is_(None),
            AssetFile.status == AssetFileStatus.ACTIVE,
        )
        originals_res = await db.execute(originals_stmt)
        originals = originals_res.scalars().all()
        if not originals:
            return 0

        root_asset = await db.get(Asset, root_asset_id)
        root_meta = dict(root_asset.metadata_ or {}) if root_asset else {}
        if (
            (root_asset and root_asset.asset_role == ASSET_ROLE_CONTAINER)
            or root_meta.get("container_type")
            or any((af.file_format or "").lower() in STRUCTURED_CONTAINER_FORMATS for af in originals)
        ):
            logger.info(
                "ConsumeAndClear: preserving original structured container upload for asset %s",
                root_asset_id,
            )
            return 0

        candidate_paths = {af.storage_path for af in originals if af.storage_path}
        protected_paths: set = set()
        if candidate_paths:
            protected_stmt = select(AssetFile.storage_path).where(
                AssetFile.storage_path.in_(candidate_paths),
                AssetFile.deleted_at.is_(None),
                AssetFile.status == AssetFileStatus.ACTIVE,
                AssetFile.purpose.in_(["data", "viz"]),
            )
            protected_res = await db.execute(protected_stmt)
            protected_paths = {row[0] for row in protected_res.all() if row[0]}

        sp = get_storage_provider()
        now = datetime.now(timezone.utc)
        purged = 0
        for af in originals:
            if af.storage_path and af.storage_path not in protected_paths:
                try:
                    await sp.delete_file(settings.storage.gcs_bucket, af.storage_path)
                except FileNotFoundError:
                    pass
                except Exception as e:
                    logger.warning(f"ConsumeAndClear: GCS delete failed for {af.storage_path}: {e}")

            af.deleted_at = now
            af.status = AssetFileStatus.PURGED
            db.add(af)
            purged += 1

        await db.commit()
        return purged

    async def delete_asset_physically(self, asset_id: str) -> None:
        """Soft-delete an asset and its physical files from storage.

        DB records are kept with deleted_at for billing audit.
        Upload records are hard-deleted inline; physical storage cleanup runs in background.
        """
        logger.info(f"AssetService: Soft-purging asset {asset_id}")
        from app.services.assets.cleanup import asset_cleanup_service

        await asset_cleanup_service.cleanup_asset(asset_id, reason="Asset deleted", include_related_assets=True)

    async def get_asset_footprint(self, asset_id: str) -> Dict[str, Any]:
        """Discover an asset's physical and complexity footprint for hardware sizing."""
        async with database_service.get_session_maker() as db:
            asset_uuid = UUID(asset_id)

            af_stmt = select(AssetFile).where(
                AssetFile.asset_id == asset_uuid,
                AssetFile.deleted_at.is_(None),
                AssetFile.status == AssetFileStatus.ACTIVE,
            )
            af_res = await db.execute(af_stmt)
            asset_files = af_res.scalars().all()
            primary_file = self._select_execution_file(asset_files)
            size_bytes = primary_file.size_bytes if primary_file and primary_file.size_bytes is not None else None

            asset_stmt = select(Asset).where(Asset.id == asset_uuid, Asset.deleted_at.is_(None))
            asset_res = await db.execute(asset_stmt)
            asset = asset_res.scalars().first()

            metadata = asset.metadata_ if asset and asset.metadata_ else {}
            footprint = self.build_asset_footprint(
                size_bytes=int(size_bytes or 0),
                metadata=metadata,
                file_format=primary_file.file_format if primary_file else None,
            ).to_dict()
            footprint["size_bytes"] = size_bytes
            footprint["size_known"] = size_bytes is not None
            return footprint

    async def get_user_used_storage_bytes(self, db: AsyncSession, user_id: UUID) -> int:
        """Calculate total storage used by a user (confirmed files + pending uploads + ready exports).

        Includes:
        1. ACTIVE data/viz files (already processed).
        2. ACTIVE original files for assets that do not yet have a processed data/viz file.
        3. PENDING uploads (currently in progress).
        4. READY exports (ephemeral but occupy real GCS space until they expire).
        """
        from app.models.exports import Export, ExportStatus

        confirmed_stmt = (
            select(func.coalesce(func.sum(AssetFile.size_bytes), 0))
            .select_from(AssetFile)
            .join(Asset, AssetFile.asset_id == Asset.id)
            .where(
                Asset.user_id == user_id,
                Asset.deleted_at.is_(None),
                is_storage_countable_asset_file(Asset, AssetFile),
            )
        )
        res_confirmed = await db.execute(confirmed_stmt)
        confirmed_bytes = res_confirmed.scalar() or 0

        pending_stmt = (
            select(func.coalesce(func.sum(Upload.file_size), 0))
            .select_from(Upload)
            .join(Asset, Upload.asset_id == Asset.id)
            .where(
                Asset.user_id == user_id,
                Asset.deleted_at.is_(None),
                Upload.status.in_([UploadStatus.UPLOADING, UploadStatus.COMPLETING]),
            )
        )
        res_pending = await db.execute(pending_stmt)
        pending_bytes = res_pending.scalar() or 0

        exports_stmt = (
            select(func.coalesce(func.sum(Export.size_bytes), 0))
            .where(
                Export.user_id == user_id,
                Export.status == ExportStatus.READY,
                Export.size_bytes.isnot(None),
            )
        )
        res_exports = await db.execute(exports_stmt)
        export_bytes = res_exports.scalar() or 0

        return int(confirmed_bytes) + int(pending_bytes) + int(export_bytes)

    async def enforce_quota(
        self,
        db: AsyncSession,
        user_id: UUID,
        extra_bytes: int = 0,
    ) -> int:
        """Raises HTTPException(413) if user's storage quota would be exceeded."""
        from app.services.config_service import config_service
        from fastapi import HTTPException

        max_storage_gb = await config_service.get_async("quota.storage_gb")
        try:
            max_storage_gb = float(max_storage_gb)
        except Exception:
            max_storage_gb = 50.0
        quota_limit = int(max_storage_gb * 1024 * 1024 * 1024)

        used_bytes = await self.get_user_used_storage_bytes(db, user_id)
        if used_bytes + int(extra_bytes or 0) > quota_limit:
            remaining = max(quota_limit - used_bytes, 0)
            raise HTTPException(
                status_code=413,
                detail={
                    "message": "Storage quota exceeded",
                    "limit_bytes": quota_limit,
                    "used_bytes": used_bytes,
                    "remaining_bytes": remaining,
                    "code": "STORAGE_QUOTA_EXCEEDED",
                },
            )
        return used_bytes


# Singleton instance
asset_service = AssetService()


async def get_session_asset_ids(session_id: str) -> list[str]:
    """Return all live asset IDs for a session."""
    async with database_service.get_session_maker() as session:
        stmt = (
            select(Asset.id)
            .where(Asset.session_id == UUID(session_id))
            .where(Asset.deleted_at.is_(None))
        )
        result = await session.execute(stmt)
        return [str(asset_id) for asset_id in result.scalars().all()]


async def get_session_asset_runtime_record(session_id: str, handle: str) -> Optional[dict[str, Any]]:
    """Resolve a session-local handle to the minimal runtime record used by workers."""
    if not session_id or not handle:
        return None

    handle_str = str(handle).strip()
    if not handle_str:
        return None

    from app.services.assets.aliases import normalize_asset_alias, resolve_session_asset_alias

    asset_id: Optional[str] = None
    alias = normalize_asset_alias(handle_str)
    if alias:
        asset_id = await resolve_session_asset_alias(session_id, alias)

    async with database_service.get_session_maker() as session:
        base_stmt = (
            select(Asset)
            .where(Asset.session_id == UUID(str(session_id)))
            .where(Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files))
        )

        asset: Optional[Asset] = None
        if asset_id:
            result = await session.execute(base_stmt.where(Asset.id == UUID(str(asset_id))))
            asset = result.scalars().first()
        else:
            try:
                handle_uuid = UUID(handle_str)
            except Exception:
                handle_uuid = None

            if handle_uuid:
                result = await session.execute(base_stmt.where(Asset.id == handle_uuid))
                asset = result.scalars().first()
            else:
                result = await session.execute(
                    base_stmt.where(
                        or_(
                            Asset.name == handle_str,
                            func.lower(Asset.name) == handle_str.lower(),
                        )
                    )
                )
                matches = list(result.scalars().all())
                asset = next((row for row in matches if row.name == handle_str), None)
                if asset is None and matches:
                    asset = matches[0]

    if not asset:
        return None
    return build_asset_runtime_record(session_id, asset)
