"""Asset result synchronization — list-based artifact registration."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.logging import logger
from app.models.files import Asset, AssetFile, AssetStatus
from app.services.assets.naming import derive_manifest_asset_name, strip_known_asset_extension
from app.services.assets.scout import reconcile_kind


class PartialSyncError(Exception):
    """Raised when some assets synced successfully but others failed.

    Callers should keep `synced` as partial results and surface `errors`
    in the task result so the agent can see which assets failed without
    losing the successfully-registered ones.
    """

    def __init__(self, message: str, *, errors: list[str], synced: list):
        super().__init__(message)
        self.errors = errors
        self.synced = synced


def _ensure_vector_delta_layer_metadata(asset: Asset) -> None:
    if getattr(asset, "kind", None) != "vector":
        return
    from app.services.gis.vector.delta_layer import ensure_delta_layer_metadata

    asset.metadata_ = ensure_delta_layer_metadata(asset.metadata_ or {})


async def sync_artifacts(
    *,
    session_id: str,
    user_id: UUID,
    artifacts: list[dict],
    task_id: Optional[UUID] = None,
) -> List[tuple[Asset, bool]]:
    """Synchronize tool-generated artifacts with the data catalog.

    This function processes the raw list of artifacts returned by tools,
    groups them by asset, enforces quotas, and updates the DB.
    """
    if not artifacts:
        return []

    from app.services.database import database_service
    from app.services.assets.service import asset_service

    # 1. Group raw artifact specs by asset_id
    grouped_assets = {}
    total_bytes = 0
    orphan_errors: list[str] = []

    for spec in artifacts:
        if not isinstance(spec, dict) or not spec.get("asset_id"):
            msg = f"malformed artifact spec — missing asset_id or not a dict: {spec!r:.200}"
            logger.error("Manifest: %s", msg)
            orphan_errors.append(msg)
            continue

        asset_id = spec["asset_id"]
        if asset_id not in grouped_assets:
            grouped_assets[asset_id] = {
                "specs": [],
                "name": spec.get("name"),
                "kind": spec.get("kind"),
                "metadata": spec.get("asset_metadata") or {},
                "root_id": spec.get("root_asset_id"),
                "parent_id": spec.get("parent_asset_id"),
                "container_id": spec.get("container_asset_id"),
                "role": spec.get("asset_role"),
            }
        
        grouped_assets[asset_id]["specs"].append(spec)
        total_bytes += int(spec.get("size") or 0)

    if not grouped_assets:
        return []

    logger.info(f"Manifest: Syncing {len(grouped_assets)} assets for session {session_id}")
    synced_assets: list[tuple[Asset, bool]] = []
    all_stale_paths = []
    asset_errors: list[str] = []

    async with database_service.get_session_maker() as db:
        # 2. Enforce Quota
        if total_bytes > 0:
            try:
                await asset_service.enforce_quota(db=db, user_id=user_id, extra_bytes=total_bytes)
            except Exception as e:
                # Best-effort cleanup of newly uploaded files on quota failure
                await _purge_spec_files(artifacts)
                raise e

        # 3. Process each grouped asset independently so one failure does not
        #    roll back assets that already registered successfully.
        for asset_id, group in grouped_assets.items():
            try:
                if not group["specs"]:
                    raise ValueError(f"Asset {asset_id} has no artifact specs")

                # Find primary data slot for naming
                primary = next((s for s in group["specs"] if s.get("purpose") == "data"), group["specs"][0])
                fallback_name = derive_manifest_asset_name(
                    explicit_name=group.get("name"),
                    filename=primary.get("filename"),
                    path=primary.get("gcs_path") or primary.get("path"),
                )

                # Infer Kind
                from app.utils.file_handling import infer_asset_kind
                filenames = [s.get("filename") or Path(s.get("gcs_path") or s.get("path", "")).name for s in group["specs"]]
                kind = group["kind"] or infer_asset_kind(filenames)
                if kind is None:
                    raise ValueError(f"Cannot determine asset kind for files: {filenames}")
                kind = reconcile_kind(kind, file_format=primary.get("file_format"), metadata=group["metadata"])

                # Resolve or Create Asset
                asset, is_new = await _resolve_asset_record(
                    db=db,
                    session_id=session_id,
                    user_id=user_id,
                    target_id=asset_id,
                    name=group["name"],
                    kind=kind,
                    metadata=group["metadata"],
                    root_id=group["root_id"],
                    parent_id=group["parent_id"],
                    container_id=group["container_id"],
                    role=group["role"],
                    task_id=task_id,
                    fallback_name=fallback_name,
                )

                # Sync Files — validate before touching the DB asset row
                stale_paths = await _sync_asset_files(
                    db=db,
                    asset=asset,
                    specs=group["specs"],
                    task_id=task_id,
                )
                all_stale_paths.extend(stale_paths)

                db.add(asset)
                await db.flush()
                await db.commit()
                await db.refresh(asset)

                if not is_new:
                    try:
                        from app.services.exports.service import export_service
                        await export_service.expire_asset_exports(db, [asset.id])
                    except Exception as exp_err:
                        logger.warning(
                            "Manifest: failed to expire exports for updated asset %s: %s",
                            asset.id, exp_err,
                        )

                synced_assets.append((asset, is_new))
            except Exception as e:
                logger.error(f"Manifest: Failed to sync asset {asset_id}: {e}", exc_info=True)
                asset_errors.append(f"asset_id={asset_id}: {e}")
                # Roll back only this asset's partial writes; keep prior successes.
                await db.rollback()

    all_errors = orphan_errors + asset_errors
    if all_errors:
        raise PartialSyncError(
            "One or more assets failed to sync",
            errors=all_errors,
            synced=synced_assets,
        )

    # 4. Post-Commit cleanup and invalidation
    try:
        from app.services.asset_metadata_cache import invalidate_asset_metadata
        for a, _ in synced_assets:
            await invalidate_asset_metadata(str(a.id))
    except Exception:
        pass

    if all_stale_paths:
        from app.core.celery.tasks.maintenance import purge_manifest_stale_paths_task
        purge_manifest_stale_paths_task.delay(list(set(all_stale_paths)))

    return synced_assets


async def _resolve_asset_record(
    *, db, session_id: str, user_id: UUID, target_id: str, name: Optional[str],
    kind: str, metadata: dict, root_id: str = None, parent_id: str = None,
    container_id: str = None, role: str = None,
    task_id: UUID = None, fallback_name: str = "Untitled",
) -> tuple[Asset, bool]:
    """Resolve an existing asset row or create a new one for synced artifacts."""
    from app.services.assets.semantics import normalize_asset_metadata
    from app.services.assets.service import asset_service
    from app.services.assets.fsm import validate_transition

    asset = None
    try:
        target_uuid = UUID(str(target_id))
        stmt = (
            select(Asset)
            .where(Asset.id == target_uuid, Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files))
        )
        asset = (await db.execute(stmt)).scalars().first()
    except (ValueError, TypeError):
        target_uuid = None

    if asset:
        validate_transition(asset.status, AssetStatus.READY)
        asset.status = AssetStatus.READY
        asset.updated_at = datetime.now(timezone.utc)
        if root_id:
            asset.root_asset_id = UUID(str(root_id))
        if parent_id:
            asset.parent_asset_id = UUID(str(parent_id))
        if container_id:
            asset.container_asset_id = UUID(str(container_id))
        if role:
            asset.asset_role = role

        asset.metadata_ = normalize_asset_metadata(metadata)
        if name and name.strip():
            clean = strip_known_asset_extension(name.strip()) or name.strip()
            if clean != asset.name:
                asset.name = await asset_service.ensure_unique_name(db, UUID(session_id), clean)
        if kind:
            asset.kind = kind
        if task_id:
            asset.created_by_task_id = task_id
        return asset, False

    # Create new
    clean_name = strip_known_asset_extension(name) if name else None
    final_name = await asset_service.ensure_unique_name(db, UUID(session_id), clean_name or fallback_name)
    new_asset = Asset(
        id=target_uuid,
        name=final_name,
        session_id=UUID(session_id),
        user_id=user_id,
        kind=kind,
        status=AssetStatus.READY,
        metadata_=normalize_asset_metadata(metadata),
        created_by_task_id=task_id,
        source="tool_generated" if task_id else "user_upload",
        root_asset_id=UUID(str(root_id)) if root_id else None,
        parent_asset_id=UUID(str(parent_id)) if parent_id else None,
        container_asset_id=UUID(str(container_id)) if container_id else None,
        asset_role=role,
    )
    new_asset.files = []
    db.add(new_asset)
    await db.flush()
    return new_asset, True


async def _sync_asset_files(*, db, asset: Asset, specs: List[dict], task_id: UUID = None) -> List[str]:
    from app.utils.file_handling import determine_file_format, canonical_display_filename
    from app.services.assets.semantics import normalize_file_metadata

    existing_by_slot = {(af.purpose, af.file_format): af for af in asset.live_files}
    stale_paths = []
    registered_files = 0

    for s in specs:
        path = s.get("gcs_path") or s.get("path")
        if not path:
            logger.error("Manifest: Skipping malformed file spec for asset %s — missing path: %r", asset.id, s)
            continue

        purpose = s.get("purpose") or "data"
        file_format = s.get("file_format") or determine_file_format(Path(path))
        if not file_format:
            logger.error(
                "Manifest: Skipping file registration for asset %s — could not determine file format for %s",
                asset.id,
                path,
            )
            continue
        filename = s.get("filename") or Path(path).name
        filename = canonical_display_filename(asset.name, file_format, filename, purpose=purpose)

        slot_key = (purpose, file_format)
        existing_af = existing_by_slot.get(slot_key)

        if existing_af:
            if existing_af.storage_path != path:
                logger.warning(
                    "Manifest: slot collision for asset %s — replacing (%s, %s) path '%s' → '%s'",
                    asset.id, purpose, file_format, existing_af.storage_path, path,
                )
                stale_paths.append(existing_af.storage_path)
                existing_af.storage_path = path
                existing_af.filename = filename
            existing_af.size_bytes = int(s.get("size") or 0)
            existing_af.metadata_ = normalize_file_metadata(s.get("metadata") or s.get("file_metadata") or {})
            existing_af.updated_at = datetime.now(timezone.utc)
        else:
            af = AssetFile(
                asset_id=asset.id,
                filename=filename,
                storage_path=path,
                size_bytes=int(s.get("size") or 0),
                file_format=file_format,
                purpose=purpose,
                source="tool_generated" if task_id else "user_upload",
                metadata_=normalize_file_metadata(s.get("metadata") or s.get("file_metadata") or {}),
                created_by_task_id=task_id,
            )
            db.add(af)
            asset.files.append(af)
        registered_files += 1

    if registered_files == 0:
        raise ValueError(f"Asset {asset.id} has no registerable files")

    return stale_paths


async def _purge_spec_files(artifacts: list[dict]) -> None:
    from app.services.storage.factory import get_storage_provider
    from app.core.config import settings
    sp, bucket = get_storage_provider(), settings.storage.gcs_bucket
    for s in artifacts:
        path = s.get("gcs_path") or s.get("path")
        if path:
            try:
                await sp.delete_file(bucket, path)
            except Exception:
                pass
