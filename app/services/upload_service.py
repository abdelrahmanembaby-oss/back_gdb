"""Upload Service - Handles resumable GCS uploads and asset promotion."""
from typing import List, Dict, Any, Optional
import asyncio
import uuid
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.models.files import Asset, AssetFile, Upload, AssetStatus, UploadStatus, AssetFileStatus
from app.models.session import Session
from app.utils.file_handling import (
    infer_asset_kind,
)
from app.core.config import settings
from app.constants.assets import (
    METADATA_VALIDATION_ERROR_KEY,
    METADATA_ERROR_MESSAGE_KEY,
    VALIDATION_ERROR_CODES,
)
from app.services.storage.factory import get_storage_provider
from app.services.assets.service import asset_service
from app.services.assets.naming import (
    derive_upload_asset_name,
    normalize_upload_filename,
)
from app.services.assets.semantics import build_original_file_metadata


class UploadService:
    """Service for managing multi-file resumable uploads to GCS."""

    def __init__(self, db_session: AsyncSession):
        """Initialize with DB session."""
        self.db = db_session
        self.storage = get_storage_provider()

    def _parse_size_bytes(self, value: Any) -> int:
        """Parse and validate size_bytes safely."""
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            # Prevent huge or malicious string integer conversion attempts
            if len(value) > 100:
                raise ValueError("Invalid size_bytes value")
            if not value.isdigit():
                raise ValueError("Invalid size_bytes value")
            return int(value)
        raise ValueError("Invalid size_bytes value")

    async def _find_resumable_asset_upload(
        self,
        *,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        asset_name: str,
        ingestion_type: Optional[str],
        files_to_process: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Return an in-flight upload session when the same files are retried.

        Browser-to-GCS uploads can fail on transient network/DNS errors after the
        asset row and resumable URL were created. Reusing that URL lets the
        browser resume from the confirmed GCS offset instead of creating another
        orphaned "uploading" asset and starting from byte zero.
        """
        if not files_to_process:
            return None

        stmt = (
            select(Asset)
            .where(
                Asset.user_id == user_id,
                Asset.session_id == session_id,
                Asset.status == AssetStatus.UPLOADING,
                Asset.deleted_at.is_(None),
            )
            .options(selectinload(Asset.uploads), selectinload(Asset.files))
            .order_by(Asset.created_at.desc())
        )
        result = await self.db.execute(stmt)
        candidates = result.scalars().all()

        expected = {
            (
                item["clean_filename"],
                item["file_format"],
                item["purpose"],
                int(item["size_bytes"] or 0),
            )
            for item in files_to_process
        }

        for asset in candidates:
            meta = asset.metadata_ or {}
            if meta.get("ingestion_type") != ingestion_type:
                continue
            if asset.name != asset_name:
                continue
            if asset.files:
                continue

            uploads = [
                upload
                for upload in asset.uploads
                if upload.status in (UploadStatus.UPLOADING, UploadStatus.COMPLETING)
                and upload.upload_type == "resumable"
                and upload.upload_url
            ]
            actual = {
                (
                    upload.filename,
                    upload.file_format,
                    upload.purpose,
                    int(upload.file_size or 0),
                )
                for upload in uploads
            }
            if actual != expected:
                continue

            uploads_response = []
            for upload in uploads:
                resume_offset = 0
                try:
                    offset = await self.storage.query_resumable_offset(upload.upload_url)
                    if offset == -1:
                        resume_offset = int(upload.file_size or 0)
                    else:
                        resume_offset = max(0, int(offset or 0))
                except Exception as exc:
                    logger.warning(
                        "[Upload] Could not query resumable offset for %s; resuming from 0 (%s)",
                        upload.filename,
                        exc,
                    )

                uploads_response.append(
                    {
                        "upload_id": str(upload.id),
                        "filename": upload.filename,
                        "file_format": upload.file_format,
                        "upload_url": upload.upload_url,
                        "upload_type": "resumable",
                        "resume_offset": resume_offset,
                        "already_completed": False,
                    }
                )

            logger.info(
                "[Upload] Resuming existing upload asset %s (%s files)",
                asset.id,
                len(uploads_response),
            )
            return {
                "asset_id": str(asset.id),
                "asset_name": asset.name,
                "preprocessing_enabled": True,
                "files": uploads_response,
            }

        return None

    async def _ensure_upload_committed_to_storage(self, upload: Upload) -> None:
        """Confirm the resumable upload is committed before promoting it.

        The browser can occasionally call /complete while GCS is still finalizing
        a resumable object. Trusting only the DB state lets scout run before GDAL
        can see the .shp/.dbf/.shx sidecars.
        """
        if upload.upload_type != "resumable" or not upload.upload_url:
            return

        expected_size = int(upload.file_size or 0)
        delays = [0.0, 0.5, 1.0, 2.0, 3.0]
        last_offset: int | None = None
        last_exists = False

        for attempt, delay in enumerate(delays, start=1):
            if delay:
                await asyncio.sleep(delay)

            last_offset = await self.storage.query_resumable_offset(upload.upload_url)
            upload_complete = last_offset == -1 or (expected_size > 0 and last_offset >= expected_size)
            if upload_complete:
                last_exists = await self.storage.file_exists(
                    settings.storage.gcs_bucket,
                    upload.object_name,
                )
                if last_exists:
                    logger.info(
                        "[Upload] Storage commit confirmed for %s (attempt=%s, expected_size=%s)",
                        upload.filename,
                        attempt,
                        expected_size,
                    )
                    return

            logger.warning(
                "[Upload] Storage commit not ready for %s "
                "(attempt=%s/%s, offset=%s, expected_size=%s, exists=%s)",
                upload.filename,
                attempt,
                len(delays),
                last_offset,
                expected_size,
                last_exists,
            )

        raise ValueError(
            "Upload is not fully committed to storage yet. Please retry the completion request."
        )

    async def _enforce_upload_quota(self, user_id: UUID, files_metadata: List[Dict[str, Any]]) -> int:
        total_bytes = 0
        for f in files_metadata:
            try:
                total_bytes += self._parse_size_bytes(f.get("size_bytes") or 0)
            except ValueError:
                from fastapi import HTTPException
                raise HTTPException(status_code=400, detail={
                    "message": "Invalid file size metadata provided",
                    "code": "INVALID_FILE_SIZE_METADATA",
                })

        if total_bytes > 0:
            await asset_service.enforce_quota(
                db=self.db,
                user_id=user_id,
                extra_bytes=total_bytes,
            )

        return total_bytes

    async def _enforce_file_size_limits(self, files_metadata: List[Dict[str, Any]]) -> None:
        """Enforce individual file size limits."""
        from app.services.config_service import config_service
        from fastapi import HTTPException

        max_file_size_gb = await config_service.get_async("quota.max_file_upload_size")
        try:
            max_file_size_gb = float(max_file_size_gb)
        except Exception:
            max_file_size_gb = 5.0

        max_file_size_bytes = int(max_file_size_gb * 1024 * 1024 * 1024)

        for file_meta in files_metadata:
            filename = file_meta.get("filename", "unknown")
            try:
                file_size = self._parse_size_bytes(file_meta.get("size_bytes") or 0)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": f"Invalid size information for file '{filename}'",
                        "code": "INVALID_FILE_SIZE",
                    },
                )

            if file_size > max_file_size_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "message": f"File '{filename}' exceeds maximum upload size limit",
                        "file_size_bytes": file_size,
                        "max_file_size_bytes": max_file_size_bytes,
                        "max_file_size_gb": max_file_size_gb,
                        "code": "FILE_SIZE_LIMIT_EXCEEDED",
                    },
                )

    async def _require_session_owner(self, session_id: UUID, user_id: UUID) -> Session:
        stmt = select(Session).where(Session.id == session_id, Session.deleted_at.is_(None))
        result = await self.db.execute(stmt)
        session = result.scalars().first()
        if not session:
            raise ValueError("Session not found")
        if session.user_id != user_id:
            raise PermissionError("User is not authorized for this session")
        return session

    async def initialize_upload_session(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        asset_name: str,
        files_metadata: List[Dict[str, Any]],
        origin: Optional[str] = None,
        ingestion_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Initialize a new resumable upload session for one or more files."""
        session_id_str = str(session_id)
        user_id_obj = user_id

        await self._require_session_owner(session_id, user_id_obj)

        logger.info(
            f"[Upload] Init session {session_id_str} for asset '{asset_name}' ({len(files_metadata)} files, type={ingestion_type})"
        )

        filenames = [f["filename"] for f in files_metadata]

        # 🚀 Ingestion Rule: Trust ingestion_type if provided
        from app.constants.formats import FORMAT_REGISTRY, STRUCTURED_CONTAINER_FORMATS
        from app.services.assets.semantics import ASSET_ROLE_CONTAINER, ASSET_ROLE_STANDALONE

        rule = FORMAT_REGISTRY.get(ingestion_type) if ingestion_type else None

        if rule:
            inferred_kind = rule.kind
        else:
            inferred_kind = infer_asset_kind(filenames)
            if inferred_kind is None:
                exts = list({Path(f).suffix.lower() for f in filenames})
                raise ValueError(f"Unsupported file type(s): {exts}. Only GIS and tabular formats are accepted.")

        # Server-side shapefile validation (required sidecars must be present)
        shp_rule = FORMAT_REGISTRY.get("shapefile")
        has_shp = any(Path(f).suffix.lower() == ".shp" for f in filenames)
        if shp_rule and has_shp:
            required_exts = set(shp_rule.required_extensions)
            groups: dict[str, set[str]] = {}
            for f in filenames:
                ext = Path(f).suffix.lower()
                stem = Path(f).stem
                if ext in required_exts or ext == shp_rule.primary_extension:
                    groups.setdefault(stem, set()).add(ext)
            missing_groups = []
            for stem, exts in groups.items():
                if shp_rule.primary_extension in exts:
                    missing = [ext for ext in required_exts if ext not in exts]
                    if missing:
                        missing_groups.append((stem, missing))
            if missing_groups:
                missing_msg = "; ".join([f"{stem}: {missing}" for stem, missing in missing_groups])
                raise ValueError(f"Shapefile upload missing required sidecars ({missing_msg}).")

        # Generic: required_one_of_extensions — at least one must be present per format
        for fmt_rule in FORMAT_REGISTRY.values():
            if not fmt_rule.required_one_of_extensions:
                continue
            primary_exts = {fmt_rule.primary_extension} | set(fmt_rule.alternate_extensions)
            if not any(Path(f).suffix.lower() in primary_exts for f in filenames):
                continue
            uploaded_exts = {Path(f).suffix.lower() for f in filenames}
            one_of = {e.lower() for e in fmt_rule.required_one_of_extensions}
            if not uploaded_exts & one_of:
                label = " or ".join(sorted(one_of))
                raise ValueError(
                    f"Geospatial {fmt_rule.display_name} requires a world file ({label}). "
                    "Plain images without spatial reference are not accepted."
                )

        final_asset_name = derive_upload_asset_name(asset_name, filenames)

        # 🚀 FRESH START POLICY:
        # We no longer "resume" or "merge" assets by name.
        # Every upload click creates a unique, isolated Asset UUID.
        # This prevents technical debt from legacy attempts and avoids "tmp_0" naming bugs.

        files_to_process = []

        for f_meta in files_metadata:
            clean_filename = normalize_upload_filename(f_meta["filename"])

            size_bytes = int(f_meta.get("size_bytes") or 0)
            from app.utils.file_handling import get_file_format_from_extension, determine_file_purpose

            ext = Path(clean_filename).suffix.lower()
            primary_exts = (
                {rule.primary_extension.lower(), *(e.lower() for e in rule.alternate_extensions)}
                if rule else set()
            )
            if f_meta.get("file_format"):
                file_format = f_meta["file_format"]
            elif rule and ext in primary_exts:
                file_format = rule.format_id
            else:
                file_format = get_file_format_from_extension(Path(clean_filename))
            purpose = f_meta.get("purpose") or determine_file_purpose(Path(clean_filename))

            is_original = purpose == "original"

            files_to_process.append(
                {
                    "meta": f_meta,
                    "clean_filename": clean_filename,
                    "size_bytes": size_bytes,
                    "file_format": file_format,
                    "purpose": purpose,
                    "is_original": is_original,
                }
            )

        # Enforce individual file size limits
        await self._enforce_file_size_limits(files_metadata)

        resumable_existing = await self._find_resumable_asset_upload(
            session_id=session_id,
            user_id=user_id_obj,
            asset_name=final_asset_name,
            ingestion_type=ingestion_type,
            files_to_process=files_to_process,
        )
        if resumable_existing:
            return resumable_existing

        logger.info(f"[Upload] Fresh start: Creating new asset record for '{final_asset_name}'")

        from app.services.assets.service import asset_service

        final_asset_name = await asset_service.ensure_unique_name(self.db, session_id, final_asset_name)

        await self._enforce_upload_quota(user_id_obj, files_metadata)

        is_structured_container = bool(rule and rule.format_id in STRUCTURED_CONTAINER_FORMATS)
        upload_total_size = sum(self._parse_size_bytes(f.get("size_bytes") or 0) for f in files_metadata)
        initial_metadata: dict[str, Any] = {
            "ingestion_type": ingestion_type,
            "source_filename": filenames[0] if filenames else final_asset_name,
            "total_size": upload_total_size,
        }
        if is_structured_container and rule:
            initial_metadata.update({
                "container_type": rule.format_id,
                "processing_capability": "container",
                "container_processing_status": "uploaded",
            })

        asset = Asset(
            user_id=user_id_obj,
            session_id=session_id,
            kind=inferred_kind,
            name=final_asset_name,
            status=AssetStatus.UPLOADING,
            asset_role=ASSET_ROLE_CONTAINER if is_structured_container else ASSET_ROLE_STANDALONE,
            metadata_=initial_metadata,
        )
        self.db.add(asset)
        await self.db.flush()

        from app.utils.files import asset_gcs_path
        import asyncio
        import httpx

        # 🚀 Parallel GCS Token Generation with Connection Pooling
        async def _init_single_file(item, client):
            clean_filename = item["clean_filename"]
            from app.utils.file_handling import get_preserved_suffix

            ext_override = get_preserved_suffix(clean_filename)

            storage_key = asset_gcs_path(session_id_str, str(asset.id), item["file_format"], extension=ext_override)

            resumable_uri = await self.storage.initiate_resumable_upload(
                bucket=settings.storage.gcs_bucket,
                key=storage_key,
                content_type="application/octet-stream",
                size_bytes=item["size_bytes"],
                origin=origin,
                client=client,
            )
            return {**item, "storage_key": storage_key, "resumable_uri": resumable_uri}

        # Fire all GCS requests at once using a shared client
        logger.info(f"[Upload] Parallelizing {len(files_to_process)} GCS token requests with pooling...")
        async with httpx.AsyncClient(timeout=30.0) as client:
            enriched_files = await asyncio.gather(*[_init_single_file(f, client) for f in files_to_process])

        uploads_response = []
        for item in enriched_files:
            current_upload = Upload(
                asset_id=asset.id,
                upload_type="resumable",
                filename=item["clean_filename"],
                file_format=item["file_format"],
                purpose=item["purpose"],
                object_name=item["storage_key"],
                upload_url=item["resumable_uri"],
                file_size=item["size_bytes"],
                status=UploadStatus.UPLOADING,
            )
            self.db.add(current_upload)
            await self.db.flush()

            uploads_response.append(
                {
                    "upload_id": str(current_upload.id),
                    "filename": item["clean_filename"],
                    "file_format": item["file_format"],
                    "upload_url": current_upload.upload_url,
                    "upload_type": "resumable",
                    "resume_offset": 0,
                    "already_completed": False,
                }
            )

        await self.db.commit()

        return {
            "asset_id": str(asset.id),
            "asset_name": asset.name,
            "preprocessing_enabled": True,
            "files": uploads_response,
        }

    async def complete_upload(self, upload_id: str, user_id: UUID) -> Dict[str, Any]:
        """Mark a single file upload as completed and promote it to an AssetFile."""
        stmt = select(Upload).where(Upload.id == UUID(upload_id)).with_for_update()
        result = await self.db.execute(stmt)
        upload = result.scalars().first()

        if not upload:
            raise ValueError("Upload session not found")

        asset_id = upload.asset_id
        filename = upload.filename
        storage_path = upload.object_name

        asset_stmt = select(Asset).where(Asset.id == asset_id, Asset.deleted_at.is_(None)).with_for_update()
        asset_res = await self.db.execute(asset_stmt)
        asset = asset_res.scalars().first()

        if not asset:
            raise ValueError("Asset not found")
        if asset.user_id != user_id:
            raise PermissionError("User is not authorized for this upload")

        if upload.status == UploadStatus.COMPLETED:
            return {
                "upload_status": "completed",
                "asset_status": asset.status,
                "final_path": storage_path,
                "processing_tasks": [],
                "already_completed": True,
            }

        if upload.status != UploadStatus.UPLOADING:
            raise ValueError(f"Upload cannot be completed from status '{upload.status}'")

        await self._ensure_upload_committed_to_storage(upload)

        logger.info(f"[Upload] Promoting file {filename} to AssetFile for asset {asset.name}")

        original_file_metadata = None
        if upload.purpose == "original":
            original_file_metadata = build_original_file_metadata(
                file_format=upload.file_format,
                filename=upload.filename,
            )

            # Standardize display filename to asset name for non-container originals.
            from app.utils.file_handling import canonical_display_filename

            filename = canonical_display_filename(
                asset.name,
                upload.file_format,
                upload.filename,
                purpose=upload.purpose,
            )

        from app.services.assets.semantics import normalize_file_metadata

        asset_file = AssetFile(
            asset_id=asset.id,
            file_format=upload.file_format,
            purpose=upload.purpose,
            filename=upload.filename,
            storage_path=upload.object_name,
            size_bytes=upload.file_size,
            source="user_upload",
            status=AssetFileStatus.ACTIVE,
            metadata_=normalize_file_metadata(original_file_metadata),
        )
        if "files" in asset.__dict__:
            asset.files.append(asset_file)

        self.db.add(asset_file)
        upload.status = UploadStatus.COMPLETED
        self.db.add(upload)
        await self.db.commit()

        asset = await self.db.get(Asset, asset_id)
        is_ready = await self._check_asset_readiness(asset)

        tasks = []
        if is_ready:
            logger.info(f"[Upload] Asset {asset.name} is fully promoted. Enqueuing ingest verification.")
            tasks = await self.enqueue_asset_ingest_verification(asset)
            await self.db.commit()
            await self.db.refresh(asset)

        # Detect scout validation failure via metadata — NOT asset.status.
        # purge_db_records_for_assets() overwrites status → CANCELLED after soft-delete,
        # but never touches metadata_, so validation_error survives the purge.
        meta = asset.metadata_ or {}
        failure_code = meta.get(METADATA_VALIDATION_ERROR_KEY) or None
        failure_message = meta.get(METADATA_ERROR_MESSAGE_KEY) or None

        # Enforce "Sanitize-by-Default" for the direct response too.
        if failure_code and failure_code not in VALIDATION_ERROR_CODES:
            failure_message = "Processing failed. Please try again or contact support."

        return {
            "upload_status": "completed",
            "asset_status": asset.status,
            "final_path": storage_path,
            "processing_tasks": tasks,
            "already_completed": False,
            "failure_code": failure_code,
            "failure_message": failure_message,
            "blocking_issues": asset.blocking_issues,
        }

    async def enqueue_asset_ingest_verification(self, asset: Asset) -> List[UUID]:
        """Advance a completed upload into backend ingest verification."""
        af_stmt = select(AssetFile).where(
            AssetFile.asset_id == asset.id, AssetFile.status == AssetFileStatus.ACTIVE, AssetFile.deleted_at.is_(None)
        )
        af_res = await self.db.execute(af_stmt)
        all_files = af_res.scalars().all()

        primary_files = [f for f in all_files if f.purpose == "original"]
        if not primary_files:
            return []

        tasks = []
        from app.core.celery.tasks.assets import scout_asset_task
        from app.services.assets.service import asset_service

        await asset_service.update_status(
            asset_id=asset.id,
            status=AssetStatus.PENDING_INGEST,
            db=self.db,
            blocking_issues=[],
        )
        await self.db.commit()

        logger.info(f"[Upload] Triggering GhostTask 'scout_asset_task' for {asset.id}")
        scout_asset_task.delay(str(asset.id))

        return tasks

    async def _check_asset_readiness(self, asset: Asset) -> bool:
        """Verify if all required files for an asset have been promoted."""
        u_stmt = select(Upload).where(
            Upload.asset_id == asset.id,
            Upload.status.in_([UploadStatus.UPLOADING, UploadStatus.COMPLETING]),
        )
        u_res = await self.db.execute(u_stmt)
        if u_res.scalars().first():
            return False

        af_stmt = select(AssetFile).where(
            AssetFile.asset_id == asset.id, AssetFile.status == AssetFileStatus.ACTIVE, AssetFile.deleted_at.is_(None)
        )
        af_res = await self.db.execute(af_stmt)
        files = af_res.scalars().all()

        if not files:
            return False

        primary = next((f for f in files if f.purpose == "original"), None) or files[0]

        from app.constants.formats import get_rule_for_extension
        from app.utils.file_handling import get_dataset_group_stem, get_logical_extension

        rule = get_rule_for_extension(Path(primary.filename).suffix.lower())

        if rule and rule.is_directory:
            return True

        required_exts = rule.required_extensions if rule else []
        primary_exts = {rule.primary_extension.lower()} | {ext.lower() for ext in rule.alternate_extensions} if rule else {
            Path(primary.filename).suffix.lower()
        }
        primary_stem = get_dataset_group_stem(primary.filename, primary_exts=primary_exts).lower()
        completed_exts = {
            get_logical_extension(f.filename)
            for f in files
            if get_dataset_group_stem(f.filename, primary_exts=primary_exts).lower() == primary_stem
        }

        missing = [ext for ext in required_exts if ext.lower() not in completed_exts]
        if missing:
            return False

        if rule and rule.required_one_of_extensions:
            one_of_exts = {e.lower() for e in rule.required_one_of_extensions}
            if not completed_exts & one_of_exts:
                return False

        return True

    async def cancel_upload(self, upload_id: str, user_id: UUID):
        """Cancel an ongoing upload session.

        Upload cancellation is asset-scoped: cancelling any in-flight member
        cancels the entire asset.
        """
        stmt = select(Upload).where(Upload.id == UUID(upload_id))
        result = await self.db.execute(stmt)
        upload = result.scalars().first()

        if not upload:
            return False

        asset_id = upload.asset_id
        asset = await self.db.get(Asset, asset_id)
        if not asset or asset.user_id != user_id:
            return False

        logger.info(f"[Upload] Hard-Cancelling upload session {upload_id} (asset={asset_id})")

        # 1. Trigger the centralized physical/DB purge for the entire asset.
        # This handles GCS deletions for both 'Upload' objects and 'AssetFiles',
        # and cleans up the task tree via the Reaper if needed.
        await asset_service.delete_asset_physically(str(asset_id))

        return True
