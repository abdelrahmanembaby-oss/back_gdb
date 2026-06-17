"""Export service — business logic for creating, querying, and managing exports."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants.formats import FORMAT_REGISTRY, get_format
from app.core.logging import logger
from app.models.exports import Export, ExportStatus
from app.models.files import Asset, AssetStatus
from app.models.session import Session
from app.services.gis.vector.crs import is_short_authority_crs, normalize_crs

EXPORT_TTL_HOURS = int(os.getenv("EXPORT_TTL_HOURS", "168"))  # 7 days
EXPORT_STALE_PENDING_HOURS = int(os.getenv("EXPORT_STALE_PENDING_HOURS", "24"))


def _slugify_filename_part(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
    value = re.sub(r"-{2,}", "-", value)
    return value.strip("-._") or "export"


def _export_crs_suffix(target_crs: str | None, native_crs: str | None = None) -> str:
    crs = target_crs or native_crs
    if not crs:
        return ""
    normalized = normalize_crs(crs)
    if not is_short_authority_crs(normalized):
        return ""
    return _slugify_filename_part(normalized.lower())


class ExportService:
    async def create_export(
        self,
        db: AsyncSession,
        asset_id: UUID,
        session_id: UUID,
        user_id: UUID,
        requested_format: str,
        target_crs: str | None = None,
    ) -> Export:
        """Validate, create an Export record, and dispatch the export_asset task."""
        from app.core.execution.dispatcher import TaskDispatcher

        fmt = get_format(requested_format)
        if fmt is None:
            raise ValueError(
                f"Unsupported export format: '{requested_format}'. "
                f"Supported: {list(FORMAT_REGISTRY.keys())}"
            )

        asset = await db.get(Asset, asset_id)
        if asset is None:
            raise ValueError(f"Asset {asset_id} not found")
        if asset.status != AssetStatus.READY.value:
            raise ValueError(f"Asset must be in READY status to export (current: {asset.status})")
        if not fmt.supports_kind(asset.kind):
            raise ValueError(
                f"Format '{requested_format}' does not support asset kind '{asset.kind}'."
            )

        if asset.kind == "raster" and fmt.gdal_driver in ("PNG", "JPEG"):
            raster_facts = (asset.metadata_ or {}).get("raster_facts", {}) or {}
            dtype = raster_facts.get("dtype", "") or ""
            if "Float" in dtype:
                format_label = "PNG" if fmt.gdal_driver == "PNG" else "JPEG"
                raise ValueError(
                    f"{format_label} cannot store floating-point data (dtype={dtype}). Export as GeoTIFF to preserve values."
                )
            if fmt.gdal_driver == "JPEG":
                width = raster_facts.get("width")
                height = raster_facts.get("height")
                if (
                    isinstance(width, int)
                    and isinstance(height, int)
                    and (width > 65500 or height > 65500)
                ):
                    raise ValueError(
                        f"JPEG export is not supported for rasters larger than 65500 pixels in either dimension "
                        f"(current: {width}x{height}). Export as GeoTIFF or PNG instead."
                    )

        if requested_format in ("kml", "geojson"):
            target_crs = "EPSG:4326"

        if target_crs:
            normalized = normalize_crs(target_crs)
            if normalized is None:
                raise ValueError(f"Invalid CRS: '{target_crs}'")
            target_crs = normalized

        if target_crs:
            crs_filter = Export.metadata_["target_crs"].astext == target_crs
        else:
            crs_filter = Export.metadata_["target_crs"].astext.is_(None)

        existing = await db.execute(
            select(Export).where(
                Export.asset_id == asset_id,
                Export.session_id == session_id,
                Export.requested_format == requested_format,
                Export.status.in_([ExportStatus.PENDING, ExportStatus.PROCESSING, ExportStatus.READY]),
                crs_filter,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise ValueError(
                f"An export for this asset in '{requested_format}' format with the selected CRS is already active or ready."
            )

        from app.services.assets.naming import derive_asset_display_name
        display_name = derive_asset_display_name(asset.name) or asset.name

        meta: dict = {"asset_name": display_name, "asset_kind": asset.kind}
        if target_crs:
            meta["target_crs"] = target_crs

        # Passthrough: native format + no reprojection → link to original file, mark READY immediately.
        # No GDAL task needed. is_passthrough flag prevents expiry cleanup from deleting the asset file.
        native_file = None
        if not target_crs:
            if requested_format == "geoparquet" and asset.kind == "vector":
                native_file = None if getattr(asset, "geoparquet_data_parts", None) else asset.geoparquet
            elif requested_format == "geotiff" and asset.kind == "raster":
                native_file = asset.cog

        if native_file is not None:
            meta["is_passthrough"] = True
            export = Export(
                asset_id=asset_id,
                user_id=user_id,
                session_id=session_id,
                requested_format=requested_format,
                status=ExportStatus.READY,
                storage_path=native_file.storage_path,
                size_bytes=native_file.size_bytes,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=EXPORT_TTL_HOURS),
                metadata_=meta,
            )
            db.add(export)
            await db.commit()
            await db.refresh(export)
            return export

        export = Export(
            asset_id=asset_id,
            user_id=user_id,
            session_id=session_id,
            requested_format=requested_format,
            status=ExportStatus.PENDING,
            metadata_=meta,
        )
        db.add(export)
        await db.commit()
        await db.refresh(export)

        task_args: dict = {
            "asset_id": str(asset_id),
            "export_id": str(export.id),
            "requested_format": requested_format,
        }
        if target_crs:
            task_args["target_crs"] = target_crs

        try:
            task = await TaskDispatcher.dispatch(
                session_id=str(session_id),
                name="export_asset",
                args=task_args,
                user_id=user_id,
                description=f"Export {asset.name} as {requested_format.upper()}",
            )
        except Exception as dispatch_err:
            meta = dict(export.metadata_ or {})
            meta["error_message"] = str(dispatch_err)[:500]
            export.metadata_ = meta
            export.status = ExportStatus.FAILED
            await db.commit()
            raise

        export.created_by_task_id = task.id
        export.status = ExportStatus.PROCESSING
        await db.commit()
        await db.refresh(export)

        return export

    async def list_exports(
        self,
        db: AsyncSession,
        session_id: UUID,
        asset_id: UUID | None = None,
    ) -> list[Export]:
        stmt = select(Export).where(Export.session_id == session_id)
        if asset_id is not None:
            stmt = stmt.where(Export.asset_id == asset_id)
        stmt = stmt.order_by(Export.created_at.desc())
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_export(self, db: AsyncSession, export_id: UUID) -> Export | None:
        return await db.get(Export, export_id)

    async def get_download_url(
        self,
        db: AsyncSession,
        export_id: UUID,
        session_id: UUID,
        user_id: UUID | None = None,
    ) -> str:
        from app.core.config import settings
        from app.services.assets.naming import derive_asset_display_name
        from app.services.storage.factory import get_storage_provider

        export = await db.get(Export, export_id)
        if export is None:
            raise ValueError(f"Export {export_id} not found")
        if str(export.session_id) != str(session_id):
            raise PermissionError("Access denied")
        if user_id is not None and str(export.user_id) != str(user_id):
            raise PermissionError("Access denied")
        if export.status == ExportStatus.EXPIRED:
            raise ValueError("Export has expired and is no longer available for download")
        if export.status != ExportStatus.READY:
            raise ValueError(f"Export is not ready (status: {export.status})")
        if not export.storage_path:
            raise ValueError("Export has no storage path")

        fmt = get_format(export.requested_format)
        asset = await db.get(Asset, export.asset_id)
        asset_name = (
            derive_asset_display_name(asset.name) or asset.name
            if asset else
            (export.metadata_ or {}).get("asset_name", "export")
        )
        target_crs = (export.metadata_ or {}).get("target_crs")
        native_crs = (asset.metadata_ or {}).get("crs") if asset else None
        filename_base = _slugify_filename_part(asset_name)
        crs_suffix = _export_crs_suffix(target_crs, native_crs)
        filename = (
            f"{filename_base}{'_' + crs_suffix if crs_suffix else ''}"
            f"{fmt.export_extension if fmt else ''}"
        )

        storage = get_storage_provider()
        return await storage.get_download_url(
            bucket=settings.storage.gcs_bucket,
            key=export.storage_path,
            filename=filename,
        )

    async def mark_failed(
        self,
        db: AsyncSession,
        export_id: UUID | str,
        error_message: str | None = None,
    ) -> None:
        export = await db.get(Export, UUID(str(export_id)))
        if export and export.status == ExportStatus.PROCESSING:
            export.status = ExportStatus.FAILED
            if error_message:
                meta = dict(export.metadata_ or {})
                meta["error_message"] = error_message[:500]
                export.metadata_ = meta
            await db.commit()

    async def mark_cancelled(
        self,
        db: AsyncSession,
        export_id: UUID | str,
    ) -> None:
        export = await db.get(Export, UUID(str(export_id)))
        if export and export.status in (ExportStatus.PENDING, ExportStatus.PROCESSING):
            export.status = ExportStatus.CANCELLED
            await db.commit()

    async def mark_ready(
        self,
        db: AsyncSession,
        export_id: UUID | str,
        storage_path: str,
        size_bytes: int,
    ) -> None:
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider

        result = await db.execute(
            select(Export).where(Export.id == UUID(str(export_id))).with_for_update()
        )
        export = result.scalar_one_or_none()
        if export is None:
            return
        if export.status == ExportStatus.PROCESSING:
            export.status = ExportStatus.READY
            export.storage_path = storage_path
            export.size_bytes = size_bytes
            export.expires_at = datetime.now(timezone.utc) + timedelta(hours=EXPORT_TTL_HOURS)
            await db.commit()
        elif export.status == ExportStatus.CANCELLED:
            # Worker completed upload after user cancelled — purge the orphaned GCS file.
            try:
                await get_storage_provider().delete_file(
                    bucket=settings.storage.gcs_bucket, key=storage_path
                )
            except Exception as e:
                logger.warning(f"mark_ready: failed to purge orphaned GCS file {storage_path}: {e}")

    async def expire_stale_exports(self, db: AsyncSession) -> int:
        """Mark exports whose expires_at has passed as expired, purge GCS files, and return count."""
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider

        now = datetime.now(timezone.utc)
        result = await db.execute(
            select(Export).where(
                Export.status == ExportStatus.READY,
                Export.expires_at <= now,
            )
        )
        exports = list(result.scalars().all())
        if not exports:
            return 0

        storage = get_storage_provider()
        for exp in exports:
            is_passthrough = (exp.metadata_ or {}).get("is_passthrough", False)
            if exp.storage_path and not is_passthrough:
                try:
                    await storage.delete_file(bucket=settings.storage.gcs_bucket, key=exp.storage_path)
                except Exception as e:
                    logger.warning(f"expire_stale_exports: failed to delete GCS file {exp.storage_path}: {e}")
            exp.status = ExportStatus.EXPIRED

        await db.commit()
        return len(exports)

    async def expire_asset_exports(self, db: AsyncSession, asset_ids: list[UUID]) -> int:
        """Mark all non-terminal exports for deleted assets as expired and purge their GCS files."""
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider

        if not asset_ids:
            return 0

        result = await db.execute(
            select(Export).where(
                Export.asset_id.in_(asset_ids),
                Export.status.notin_([ExportStatus.EXPIRED, ExportStatus.FAILED, ExportStatus.CANCELLED]),
            )
        )
        exports = list(result.scalars().all())
        if not exports:
            return 0

        storage = get_storage_provider()
        for exp in exports:
            is_passthrough = (exp.metadata_ or {}).get("is_passthrough", False)
            if exp.storage_path and exp.status == ExportStatus.READY and not is_passthrough:
                try:
                    await storage.delete_file(bucket=settings.storage.gcs_bucket, key=exp.storage_path)
                except Exception as e:
                    logger.warning(f"expire_asset_exports: failed to delete GCS file {exp.storage_path}: {e}")
            exp.status = ExportStatus.EXPIRED

        await db.commit()
        return len(exports)

    async def expire_session_exports(self, db: AsyncSession, session_id: UUID | str) -> int:
        """Mark all non-terminal exports for a deleted session as expired.

        Called by cleanup_session_storage_task after GCS prefix deletion so DB rows
        reflect the fact that their files are gone.
        """
        import sqlalchemy as sa

        result = await db.execute(
            select(Export).where(
                Export.session_id == UUID(str(session_id)),
                Export.status.notin_([ExportStatus.EXPIRED, ExportStatus.FAILED, ExportStatus.CANCELLED]),
            )
        )
        exports = list(result.scalars().all())
        for exp in exports:
            exp.status = ExportStatus.EXPIRED
        if exports:
            await db.commit()
        return len(exports)

    async def expire_orphaned_exports(self, db: AsyncSession) -> int:
        """Expire READY exports whose session has been soft-deleted but cleanup task never ran.

        Covers the gap where the Celery worker was down during session deletion so
        expire_session_exports was never called, leaving exports stuck as READY.
        """
        from app.core.config import settings
        from app.services.storage.factory import get_storage_provider

        result = await db.execute(
            select(Export)
            .join(Session, Export.session_id == Session.id)
            .where(
                Export.status == ExportStatus.READY,
                Session.deleted_at.isnot(None),
            )
        )
        exports = list(result.scalars().all())
        if not exports:
            return 0

        storage = get_storage_provider()
        for exp in exports:
            is_passthrough = (exp.metadata_ or {}).get("is_passthrough", False)
            if exp.storage_path and not is_passthrough:
                try:
                    await storage.delete_file(bucket=settings.storage.gcs_bucket, key=exp.storage_path)
                except Exception as e:
                    logger.warning(f"expire_orphaned_exports: failed to delete GCS file {exp.storage_path}: {e}")
            exp.status = ExportStatus.EXPIRED

        await db.commit()
        return len(exports)

    async def cancel_export(
        self,
        db: AsyncSession,
        export_id: UUID,
        session_id: UUID,
    ) -> None:
        from app.services.tasks.service import task_service

        export = await db.get(Export, export_id)
        if export is None:
            raise ValueError(f"Export {export_id} not found")
        if str(export.session_id) != str(session_id):
            raise PermissionError("Access denied")
        if export.status not in (ExportStatus.PENDING, ExportStatus.PROCESSING):
            raise ValueError(f"Export cannot be cancelled (status: {export.status})")

        if export.created_by_task_id:
            await task_service.cancel_task_for_deleted_asset(
                export.created_by_task_id,
                reason="Cancelled by user",
            )

        export.status = ExportStatus.CANCELLED
        await db.commit()

    async def delete_export(self, db: AsyncSession, export_id: UUID, session_id: UUID) -> None:
        export = await db.get(Export, export_id)
        if export is None:
            raise ValueError(f"Export {export_id} not found")
        if str(export.session_id) != str(session_id):
            raise PermissionError("Access denied")

        if export.status in (ExportStatus.PENDING, ExportStatus.PROCESSING):
            if export.created_by_task_id:
                from app.services.tasks.service import task_service
                await task_service.cancel_task_for_deleted_asset(
                    export.created_by_task_id, reason="Export deleted by user"
                )

        is_passthrough = (export.metadata_ or {}).get("is_passthrough", False)
        gcs_path_to_purge: str | None = None
        if export.storage_path and export.status == ExportStatus.READY and not is_passthrough:
            gcs_path_to_purge = export.storage_path

        await db.delete(export)
        await db.commit()

        if gcs_path_to_purge:
            from app.core.celery.tasks.maintenance import purge_manifest_stale_paths_task
            purge_manifest_stale_paths_task.delay([gcs_path_to_purge])

    async def fail_stale_pending_exports(self, db: AsyncSession) -> int:
        """Mark PENDING/PROCESSING exports older than EXPORT_STALE_PENDING_HOURS as FAILED.

        These are exports whose Celery task never completed (worker crash, task hang).
        No GCS file exists for them so no storage cleanup is needed.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=EXPORT_STALE_PENDING_HOURS)
        result = await db.execute(
            select(Export).where(
                Export.status.in_([ExportStatus.PENDING, ExportStatus.PROCESSING]),
                Export.created_at <= cutoff,
            )
        )
        exports = list(result.scalars().all())
        for exp in exports:
            exp.status = ExportStatus.FAILED
        if exports:
            await db.commit()
        return len(exports)


export_service = ExportService()
