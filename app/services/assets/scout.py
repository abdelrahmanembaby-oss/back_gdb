"""Scout logic — lightweight cloud metadata extraction at upload time.

All DB writes are done via the update_status_fn callback injected by AssetService,
so this module has zero dependency on asset_service.py (no circular imports).
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import logger
from app.constants.assets import (
    AssetKind,
    METADATA_VALIDATION_ERROR_KEY,
    METADATA_ERROR_MESSAGE_KEY,
)
from app.models.files import Asset, AssetFileStatus, AssetStatus
from app.services.assets.scout_validation import (
    ScoutValidationIssue,
    apply_catalog_handoff,
    build_validation_result,
    validate_flatgeobuf_version,
    validate_invalid_raster_prj,
    validate_missing_raster_crs,
    validate_missing_vector_crs,
    validate_vector_readability,
)


@dataclass
class ScoutReport:
    """Report containing discovered metadata and suggested asset state changes."""

    metadata: Dict[str, Any]
    suggested_status: Optional[AssetStatus] = None
    is_already_optimized: bool = False
    blocking_issues: Optional[list[dict[str, Any]]] = None


def _is_missing_cloud_object_error(detail: Any) -> bool:
    """Detect GDAL /vsigs/ object-missing errors that should be retried."""
    message = str(detail or "").lower()
    if "/vsigs/" not in message:
        return False
    return (
        "does not exist" in message
        or "not recognized as a supported dataset name" in message
        or "no such file" in message
    )


def _apply_crs_override(metadata: dict[str, Any], asset: Asset) -> dict[str, Any]:
    updated = dict(metadata or {})
    override_crs = (asset.metadata_ or {}).get("crs_override")
    if not override_crs:
        return updated

    if asset.kind == AssetKind.RASTER:
        raster_facts = dict(updated.get("raster_facts") or {})
        raster_facts["crs"] = override_crs
        updated["raster_facts"] = raster_facts
    else:
        updated["crs"] = override_crs
    return updated


async def _resolve_uploaded_raster_prj_crs(asset: Asset, primary_file: Any) -> Optional[str]:
    """Download a raster plus same-stem .prj sidecar and resolve CRS locally."""
    prj_sidecar = next(
        (
            f
            for f in asset.files
            if f.purpose == "sidecar"
            and f.deleted_at is None
            and Path(f.filename).suffix.lower() == ".prj"
        ),
        None,
    )
    if prj_sidecar is None:
        return None

    from app.core.config import settings
    from app.services.gis.raster.metadata import resolve_raster_prj_crs
    from app.services.storage.factory import get_storage_provider

    storage_provider = get_storage_provider()
    with TemporaryDirectory(prefix="scout-raster-prj-") as tmp_dir:
        local_primary = Path(tmp_dir) / Path(primary_file.storage_path).name
        local_prj = local_primary.with_suffix(".prj")

        await storage_provider.download_file_to_path(
            settings.storage.gcs_bucket,
            primary_file.storage_path,
            str(local_primary),
        )
        await storage_provider.download_file_to_path(
            settings.storage.gcs_bucket,
            prj_sidecar.storage_path,
            str(local_prj),
        )
        return resolve_raster_prj_crs(local_primary)


def _is_uploaded_shapefile_primary(primary_file: Any) -> bool:
    """Return True when the primary upload is a Shapefile .shp component."""
    filename = getattr(primary_file, "filename", "") or ""
    file_format = (getattr(primary_file, "file_format", "") or "").lower()
    return file_format == "shapefile" or Path(filename).suffix.lower() == ".shp"


def _collect_uploaded_shapefile_components(asset: Asset, primary_file: Any) -> dict[str, Any]:
    """Collect same-stem uploaded Shapefile components keyed by logical extension."""
    from app.constants.formats import get_rule_for_extension
    from app.utils.file_handling import get_dataset_group_stem, get_logical_extension

    rule = get_rule_for_extension(".shp")
    primary_exts = {".shp"}
    if rule:
        primary_exts.update(ext.lower() for ext in rule.alternate_extensions)

    primary_stem = get_dataset_group_stem(primary_file.filename, primary_exts=primary_exts).lower()
    components: dict[str, Any] = {}
    for file in asset.files or []:
        if file.deleted_at is not None or file.status != AssetFileStatus.ACTIVE:
            continue
        if file.purpose not in {"original", "sidecar"}:
            continue
        if get_dataset_group_stem(file.filename, primary_exts=primary_exts).lower() != primary_stem:
            continue
        components[get_logical_extension(file.filename)] = file

    required_exts = {".shp", ".shx", ".dbf"}
    if rule:
        required_exts.update(ext.lower() for ext in rule.required_extensions)
    missing = sorted(ext for ext in required_exts if ext not in components)
    if missing:
        raise IOError(
            "shapefile_bundle_incomplete: "
            f"asset={asset.id} missing_extensions={missing}"
        )
    return components


def _summarize_shapefile_components(components: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return a compact DB-safe component summary for deferred scout metadata."""
    summary: dict[str, dict[str, Any]] = {}
    for ext, file in sorted(components.items()):
        summary[ext] = {
            "filename": getattr(file, "filename", None),
            "size_bytes": getattr(file, "size_bytes", None) or 0,
            "purpose": getattr(file, "purpose", None),
        }
    return summary


def _build_deferred_shapefile_metadata(
    *,
    asset: Asset,
    primary_file: Any,
    components: dict[str, Any],
    reason: str,
    threshold_bytes: int,
) -> dict[str, Any]:
    """Build lightweight metadata when full cloud scout is intentionally deferred."""
    component_summary = _summarize_shapefile_components(components)
    bundle_size = sum((item.get("size_bytes") or 0) for item in component_summary.values())
    metadata: dict[str, Any] = {
        "file_format": "shapefile",
        "scout_mode": "lightweight",
        "scout_deferred_to_preprocess": True,
        "scout_deferred_reason": reason,
        "scout_deferred_threshold_bytes": threshold_bytes,
        "source_filename": getattr(primary_file, "filename", None),
        "source_size_bytes": getattr(primary_file, "size_bytes", None) or 0,
        "bundle_size_bytes": bundle_size,
        "shapefile_components": component_summary,
        "has_prj_sidecar": ".prj" in components,
        "crs_deferred_to_preprocess": True,
    }
    crs_override = (asset.metadata_ or {}).get("crs_override")
    if crs_override:
        metadata["crs"] = crs_override
        metadata["crs_deferred_to_preprocess"] = False
    return metadata


async def _extract_uploaded_shapefile_metadata(
    *,
    asset: Asset,
    primary_file: Any,
    bucket: str,
    kind: AssetKind,
) -> dict[str, Any]:
    """Download a Shapefile bundle locally before metadata extraction.

    GDAL's /vsigs/ path can lag or cache sidecar misses immediately after
    multipart uploads. A local staging directory is deterministic and matches
    the later worker execution path.
    """
    from app.services.storage.factory import get_storage_provider
    from app.utils.gis_metadata import extract_metadata
    from fastapi.concurrency import run_in_threadpool

    storage_provider = get_storage_provider()
    components = _collect_uploaded_shapefile_components(asset, primary_file)

    with TemporaryDirectory(prefix=f"scout-shp-{asset.id}-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged: list[tuple[str, Path]] = []

        async def _download_component(ext: str, file: Any) -> None:
            if not file.storage_path:
                raise IOError(
                    "shapefile_bundle_missing_storage_path: "
                    f"{ext} has no storage_path for asset={asset.id}"
                )
            destination = tmp_root / Path(file.filename).name
            try:
                await storage_provider.download_file_to_path(
                    bucket,
                    file.storage_path,
                    str(destination),
                )
            except FileNotFoundError as exc:
                raise IOError(
                    "shapefile_bundle_not_downloadable: "
                    f"{ext} missing at gs://{bucket}/{file.storage_path}"
                ) from exc
            except Exception as exc:
                raise IOError(
                    "shapefile_bundle_download_failed: "
                    f"{ext} could not be downloaded from gs://{bucket}/{file.storage_path}: {exc}"
                ) from exc

            size = destination.stat().st_size if destination.exists() else 0
            if size <= 0:
                raise IOError(
                    "shapefile_bundle_download_empty: "
                    f"{ext} downloaded as {size} bytes from gs://{bucket}/{file.storage_path}"
                )
            staged.append((ext, destination))

        download_started_at = time.monotonic()
        await asyncio.gather(*(
            _download_component(ext, file)
            for ext, file in sorted(components.items())
        ))
        local_primary = tmp_root / Path(primary_file.filename).name
        logger.info(
            "Scout: Using local Shapefile staging for asset=%s components=%s elapsed_ms=%.1f bytes=%s",
            asset.id,
            sorted(components.keys()),
            (time.monotonic() - download_started_at) * 1000,
            sum(path.stat().st_size for _, path in staged if path.exists()),
        )
        return await run_in_threadpool(extract_metadata, local_primary, kind, primary_file.size_bytes)


def reconcile_kind(
    current_kind: AssetKind,
    *,
    file_format: str | None = None,
    metadata: dict | None = None,
) -> AssetKind:
    """Derive asset kind from file_format or metadata structure.

    Priority (highest → lowest):
    1. INTERNAL_FORMAT_KINDS[file_format] — explicit format beats everything
    2. Metadata structure — raster_facts → RASTER, geometry keys → VECTOR
    3. current_kind — never downgrade
    """
    from app.constants.assets import INTERNAL_FORMAT_KINDS

    if file_format:
        kind = INTERNAL_FORMAT_KINDS.get(file_format)
        if kind:
            return kind

        # Plain parquet — promote to VECTOR only if metadata shows geometry, else TABULAR.
        # Mirrors the scout body logic (lines ~244-250) so manifest sync gets the correct kind.
        if file_format == "parquet":
            if metadata and isinstance(metadata, dict):
                if metadata.get("geometry_types") or metadata.get("bounds_wgs84") or metadata.get("crs"):
                    return AssetKind.VECTOR
            return AssetKind.TABULAR

        # CSV is always tabular.
        if file_format == "csv":
            return AssetKind.TABULAR

    if metadata and isinstance(metadata, dict):
        if metadata.get("raster_facts") or metadata.get("pixel_size") or metadata.get("bands_count"):
            return AssetKind.RASTER
        first_layer = (metadata.get("layers") or [{}])[0]
        if (
            metadata.get("geometry_types")
            or metadata.get("bounds_wgs84")
            or metadata.get("crs")
            or first_layer.get("geometry_types")
            or first_layer.get("bounds_wgs84")
            or first_layer.get("crs")
        ):
            return AssetKind.VECTOR

    return current_kind


async def perform_scout(
    db: AsyncSession,
    asset_id: str,
    apply_changes: bool,
    update_status_fn: Callable,
) -> ScoutReport:
    """Extract cloud metadata and return a ScoutReport.

    Args:
        db: Active async DB session.
        asset_id: UUID string of the asset to scout.
        apply_changes: When True, writes status/metadata to DB and commits.
        update_status_fn: Async callable — asset_service.update_status().
            Signature: (asset_id, status, db, metadata=...) -> Asset
    """
    from app.utils.gis_metadata import extract_metadata
    from app.constants.formats import (
        get_format,
        get_rule_for_extension,
        METADATA_SLOW_SCAN_FORMATS,
        STRUCTURED_CONTAINER_FORMATS,
    )
    from app.core.config import settings
    from app.constants.assets import METADATA_SCOUT_TIMEOUT_SECONDS
    from app.services.assets.semantics import ASSET_ROLE_CONTAINER
    from fastapi.concurrency import run_in_threadpool

    asset_uuid = UUID(asset_id)
    stmt = select(Asset).where(Asset.id == asset_uuid, Asset.deleted_at.is_(None)).options(selectinload(Asset.files))
    res = await db.execute(stmt)
    asset = res.scalars().first()

    if not asset:
        raise ValueError(f"Asset {asset_id} not found")

    logger.info(f"Scout: Asset {asset_id} loaded with {len(asset.files)} total files.")

    primary_file = asset.original
    if not primary_file:
        logger.warning(f"Scout: Asset {asset_id} has no primary file — cannot scout")
        return ScoutReport(metadata={"error": "No primary file found"})

    suffix = Path(primary_file.filename).suffix.lower()
    file_fmt = (primary_file.file_format or suffix.lstrip(".")).lower()
    rule = get_format(file_fmt) or get_rule_for_extension(suffix)
    if not rule:
        logger.warning(f"Scout: Asset {asset_id} has unsupported format: {primary_file.filename}")
        return ScoutReport(metadata={"error": f"Unsupported format: {primary_file.filename}"})

    if file_fmt in STRUCTURED_CONTAINER_FORMATS:
        metadata = {
            "container_type": file_fmt,
            "file_format": file_fmt,
            "source_filename": primary_file.filename,
            "source_size_bytes": primary_file.size_bytes or 0,
            "total_size": primary_file.size_bytes or 0,
            "processing_capability": "container",
            "container_processing_status": "queued",
            "scout_mode": "container_deferred",
            "scout_deferred_to_preprocess": True,
        }
        report = ScoutReport(metadata=metadata, suggested_status=AssetStatus.PROCESSING)
        if apply_changes:
            asset.asset_role = ASSET_ROLE_CONTAINER
            await update_status_fn(
                asset_id=asset.id,
                status=AssetStatus.PROCESSING,
                db=db,
                metadata=report.metadata,
                blocking_issues=[],
            )
            await db.commit()
        return report

    # Fast-exit for slow-scan formats (GeoJSON, KML, GML, GPX) — no header index,
    # GDAL must stream the entire file to count features, which is prohibitively
    # slow and adds no value: CRS is always EPSG:4326 (GDAL default per RFC 7946)
    # and feature_count is extracted from the GeoParquet footer after preprocess anyway.
    # Exception: if a crs_override is already set, fall through so _apply_crs_override
    # takes effect and the CRS assignment is not silently lost.
    file_size = primary_file.size_bytes or 0
    has_crs_override = bool((asset.metadata_ or {}).get("crs_override"))
    effective_kind = rule.kind
    if file_fmt in METADATA_SLOW_SCAN_FORMATS and not has_crs_override:
        logger.info(
            f"Scout: Deferring metadata for {primary_file.filename} "
            f"({file_size / 1e6:.1f} MB, format={file_fmt}) — slow-scan format, skipping scout"
        )
        report = ScoutReport(
            metadata={"deferred": "slow_scan_format", "file_format": file_fmt},
            suggested_status=AssetStatus.PROCESSING,
        )
        if apply_changes:
            await update_status_fn(
                asset_id=asset.id,
                status=AssetStatus.PROCESSING,
                db=db,
                metadata=report.metadata,
                blocking_issues=[],
            )
            await db.commit()
        return report

    if effective_kind == AssetKind.VECTOR and _is_uploaded_shapefile_primary(primary_file):
        components = _collect_uploaded_shapefile_components(asset, primary_file)
        bundle_size = sum(getattr(file, "size_bytes", None) or 0 for file in components.values())
        lightweight_threshold = int(os.getenv("SHAPEFILE_LIGHTWEIGHT_SCOUT_MIN_BYTES", str(50 * 1024 * 1024)))
        if bundle_size >= lightweight_threshold:
            metadata = _build_deferred_shapefile_metadata(
                asset=asset,
                primary_file=primary_file,
                components=components,
                reason="large_shapefile_remote_scout",
                threshold_bytes=lightweight_threshold,
            )
            logger.info(
                "Scout: Deferring heavy Shapefile metadata extraction asset=%s bundle_size_bytes=%s threshold_bytes=%s components=%s",
                asset_id,
                bundle_size,
                lightweight_threshold,
                sorted(components.keys()),
            )
            report = ScoutReport(metadata=metadata, suggested_status=AssetStatus.PROCESSING)
            if apply_changes:
                await update_status_fn(
                    asset_id=asset.id,
                    status=AssetStatus.PROCESSING,
                    db=db,
                    metadata=report.metadata,
                    blocking_issues=[],
                )
                await db.commit()
                logger.info(f"Scout: Lightweight Shapefile scout committed for {asset_id}")
            return report

    cloud_path = primary_file.storage_path
    cloud_uri = f"gs://{settings.storage.gcs_bucket}/{cloud_path}"
    cloud_vsi_uri = cloud_uri.replace("gs://", "/vsigs/")
    logger.info(f"Scout: Starting metadata extraction for {primary_file.filename} at {cloud_uri}")
    worker_context = {
        "asset_id": asset_id,
        "pid": os.getpid(),
        "thread": threading.current_thread().name,
        "cloud_run_revision": os.getenv("K_REVISION", ""),
        "cloud_run_service": os.getenv("K_SERVICE", ""),
        "cloud_run_execution": os.getenv("CLOUD_RUN_EXECUTION", ""),
    }

    started_at = time.monotonic()

    scout_timeout = METADATA_SCOUT_TIMEOUT_SECONDS

    precheck_issues = validate_flatgeobuf_version(cloud_vsi_uri if str(cloud_uri).startswith("gs://") else cloud_uri)
    if precheck_issues:
        validation = build_validation_result(
            metadata={},
            default_status=AssetStatus.FAILED,
            issues=precheck_issues,
        )
        report = ScoutReport(
            metadata=validation.metadata,
            suggested_status=validation.suggested_status,
            blocking_issues=validation.blocking_issues,
        )
        if apply_changes:
            await update_status_fn(
                asset_id=asset.id,
                status=report.suggested_status or asset.status,
                db=db,
                metadata=report.metadata,
                blocking_issues=report.blocking_issues or [],
            )
            await db.commit()
        return report

    metadata: dict[str, Any] = {}
    file_metadata = None
    report = ScoutReport(metadata={})

    if effective_kind != AssetKind.RASTER:
        try:
            if effective_kind == AssetKind.VECTOR and _is_uploaded_shapefile_primary(primary_file):
                metadata_coro = _extract_uploaded_shapefile_metadata(
                    asset=asset,
                    primary_file=primary_file,
                    bucket=settings.storage.gcs_bucket,
                    kind=effective_kind,
                )
            else:
                metadata_coro = run_in_threadpool(
                    extract_metadata,
                    cloud_uri,
                    effective_kind,
                    primary_file.size_bytes,
                )
            metadata = await asyncio.wait_for(
                metadata_coro,
                timeout=scout_timeout,
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - started_at
            logger.warning(f"Scout: Metadata extraction timed out for {asset_id} after {elapsed:.1f}s")
            timeout_status = (
                AssetStatus.PROCESSING if effective_kind in [AssetKind.RASTER, AssetKind.VECTOR] else AssetStatus.READY
            )
            report = ScoutReport(
                metadata={
                    "scout_mode": "timeout_fallback",
                    "scout_deferred_to_preprocess": effective_kind in [AssetKind.RASTER, AssetKind.VECTOR],
                    "scout_deferred_reason": "metadata_extraction_timeout",
                    "scout_elapsed_seconds": round(elapsed, 3),
                    "file_format": file_fmt,
                },
                suggested_status=(
                    AssetStatus.PROCESSING if effective_kind in [AssetKind.RASTER, AssetKind.VECTOR] else AssetStatus.READY
                ),
            )
            if apply_changes:
                await update_status_fn(
                    asset_id=asset.id,
                    status=timeout_status,
                    db=db,
                    metadata=report.metadata,
                    blocking_issues=[],
                )
                await db.commit()
                logger.info(
                    "Scout: Timeout fallback committed asset=%s status=%s deferred_to_preprocess=%s",
                    asset_id,
                    timeout_status,
                    report.metadata.get("scout_deferred_to_preprocess"),
                )
            return report
        except IOError:
            raise
        except Exception as e:
            if _is_missing_cloud_object_error(e):
                raise IOError(str(e)) from e
            elapsed = time.monotonic() - started_at
            logger.warning(f"Scout: Metadata extraction failed for {asset_id} after {elapsed:.1f}s: {e}")
            fallback_status = (
                AssetStatus.PROCESSING if effective_kind in [AssetKind.RASTER, AssetKind.VECTOR] else AssetStatus.READY
            )
            report = ScoutReport(
                metadata={
                    "scout_mode": "error_fallback",
                    "scout_deferred_to_preprocess": effective_kind in [AssetKind.RASTER, AssetKind.VECTOR],
                    "scout_deferred_reason": "metadata_extraction_failed",
                    "scout_error": str(e),
                    "scout_elapsed_seconds": round(elapsed, 3),
                    "file_format": file_fmt,
                },
                suggested_status=(
                    AssetStatus.PROCESSING if effective_kind in [AssetKind.RASTER, AssetKind.VECTOR] else AssetStatus.READY
                ),
            )
            if apply_changes:
                await update_status_fn(
                    asset_id=asset.id,
                    status=fallback_status,
                    db=db,
                    metadata=report.metadata,
                    blocking_issues=[],
                )
                await db.commit()
                logger.info(
                    "Scout: Error fallback committed asset=%s status=%s deferred_to_preprocess=%s",
                    asset_id,
                    fallback_status,
                    report.metadata.get("scout_deferred_to_preprocess"),
                )
            return report

        elapsed = time.monotonic() - started_at
        if elapsed > 5:
            logger.warning(f"Scout: Metadata extraction slow for {asset_id}: {elapsed:.1f}s")

        # Reconcile kind from file_format + extracted metadata (single source of truth).
        # Catches: GeoParquet uploaded as OTHER, plain parquet → TABULAR, CSV → TABULAR.
        reconciled = reconcile_kind(
            effective_kind,
            file_format=primary_file.file_format,
            metadata=metadata if isinstance(metadata, dict) else None,
        )
        if reconciled != effective_kind:
            logger.info(f"Scout: Kind reconciled {effective_kind} → {reconciled} for {asset_id}")
            effective_kind = reconciled
        if asset.kind != effective_kind:
            logger.info(f"Scout: Syncing asset.kind {asset.kind} → {effective_kind} for {asset_id}")
            asset.kind = effective_kind
            db.add(asset)
            await db.flush()

        metadata = _apply_crs_override(metadata, asset)
        metadata.pop("driver", None)
        metadata.pop(METADATA_VALIDATION_ERROR_KEY, None)
        metadata.pop(METADATA_ERROR_MESSAGE_KEY, None)
        report = ScoutReport(metadata=metadata)
        logger.info(f"Scout: Metadata extraction complete for {asset_id}")

        metadata_error = metadata.get("error") if isinstance(metadata, dict) else None
        if _is_missing_cloud_object_error(metadata_error):
            raise IOError(str(metadata_error))

    _pending_format: Optional[str] = None

    if effective_kind not in [AssetKind.RASTER, AssetKind.VECTOR]:
        report.suggested_status = AssetStatus.READY

    elif effective_kind == AssetKind.RASTER:
        has_prj_sidecar = any(Path(f.filename).suffix.lower() == ".prj" for f in asset.files if f.purpose == "sidecar")
        has_aux_xml_sidecar = any(
            f.filename.lower().endswith(".aux.xml") for f in asset.files if f.purpose == "sidecar"
        )
        try:
            elapsed_so_far = time.monotonic() - started_at
            remaining_budget = max(scout_timeout - elapsed_so_far, 10)
            logger.info(
                "Scout: Raster state inspection starting asset=%s path=%s remaining_budget=%.1fs has_prj_sidecar=%s has_aux_xml_sidecar=%s pid=%s thread=%s revision=%s service=%s execution=%s",
                asset_id,
                cloud_uri,
                remaining_budget,
                has_prj_sidecar,
                has_aux_xml_sidecar,
                worker_context["pid"],
                worker_context["thread"],
                worker_context["cloud_run_revision"],
                worker_context["cloud_run_service"],
                worker_context["cloud_run_execution"],
            )
            from app.services.gis.raster.metadata import inspect_raster_source_state
            raster_state = await asyncio.wait_for(
                run_in_threadpool(
                    inspect_raster_source_state,
                    cloud_uri,
                    size_bytes=primary_file.size_bytes,
                    source_crs_override=(asset.metadata_ or {}).get("crs_override"),
                    check_cog_validity=not has_prj_sidecar and not has_aux_xml_sidecar,
                ),
                timeout=remaining_budget,
            )
            logger.info(
                "Scout: Raster state inspection completed asset=%s elapsed=%.2fs metadata_error=%s resolved_crs=%s is_cog=%s",
                asset_id,
                time.monotonic() - started_at,
                (raster_state.get("metadata") or {}).get("error"),
                raster_state.get("resolved_crs"),
                raster_state.get("is_cog"),
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - started_at
            logger.warning(f"Scout: Raster state inspection timed out for {asset_id} after {elapsed:.1f}s")
            return ScoutReport(
                metadata={"error": "raster_state_timeout"},
                suggested_status=AssetStatus.PROCESSING,
            )
        except Exception as exc:
            elapsed = time.monotonic() - started_at
            logger.warning(
                "Scout: Raster state inspection failed asset=%s elapsed=%.2fs path=%s error=%s pid=%s thread=%s revision=%s service=%s execution=%s",
                asset_id,
                elapsed,
                cloud_uri,
                exc,
                worker_context["pid"],
                worker_context["thread"],
                worker_context["cloud_run_revision"],
                worker_context["cloud_run_service"],
                worker_context["cloud_run_execution"],
            )
            if _is_missing_cloud_object_error(exc):
                raise IOError(str(exc)) from exc
            raise
        metadata = dict(raster_state.get("metadata") or metadata)
        raster_error = metadata.get("error") if isinstance(metadata, dict) else None
        if _is_missing_cloud_object_error(raster_error):
            raise IOError(str(raster_error))
        from app.services.gis.raster.metadata import finalize_raster_source_state, split_raster_metadata

        raster_crs = raster_state.get("resolved_crs")
        prj_validation_error: Optional[str] = None

        if has_prj_sidecar and not raster_crs:
            try:
                raster_crs = await _resolve_uploaded_raster_prj_crs(asset, primary_file)
            except FileNotFoundError as exc:
                logger.warning("Scout: Raster .prj validation download missing asset=%s error=%s", asset_id, exc)
                raise IOError(str(exc)) from exc
            except Exception as exc:
                prj_validation_error = str(exc)
                logger.warning(
                    "Scout: Raster .prj sidecar validation failed asset=%s path=%s error=%s",
                    asset_id,
                    cloud_uri,
                    exc,
                )
            raster_state = finalize_raster_source_state(
                metadata=metadata,
                normalized_path=cloud_uri,
                source_crs_override=(asset.metadata_ or {}).get("crs_override"),
                fallback_resolved_crs=raster_crs,
                fallback_crs_error=prj_validation_error,
                check_cog_validity=False,
            )
            metadata = dict(raster_state.get("metadata") or metadata)
            raster_crs = raster_state.get("resolved_crs")
            prj_validation_error = raster_state.get("prj_error")

        metadata, file_metadata = split_raster_metadata(metadata)
        metadata.pop(METADATA_VALIDATION_ERROR_KEY, None)
        metadata.pop(METADATA_ERROR_MESSAGE_KEY, None)
        report.metadata = metadata

        raster_issues: list[ScoutValidationIssue] = []
        if not settings.ai.skip_crs_validation:
            raster_issues.extend(validate_invalid_raster_prj(prj_error=prj_validation_error))
            raster_issues.extend(
                validate_missing_raster_crs(
                    raster_crs=raster_crs,
                    has_prj_sidecar=has_prj_sidecar or has_aux_xml_sidecar,
                )
            )

        if raster_issues:
            logger.warning(
                f"Scout: Raster {asset_id} requires user CRS assignment after scout validation"
            )
            metadata = apply_catalog_handoff(metadata, raster_issues, kind=AssetKind.RASTER)
            validation = build_validation_result(
                metadata=metadata,
                default_status=AssetStatus.PROCESSING,
                issues=raster_issues,
            )
            report = ScoutReport(
                metadata=validation.metadata,
                suggested_status=validation.suggested_status,
                blocking_issues=validation.blocking_issues,
            )
        else:
            if not raster_crs:
                logger.info(f"Scout: Raster {asset_id} has no embedded CRS but CRS sidecar uploaded — deferring")
            cog_valid = bool(raster_state.get("is_cog"))
            if cog_valid:
                logger.info(f"Scout: Asset {asset_id} identified as already valid COG.")
                report.suggested_status = AssetStatus.READY
                report.is_already_optimized = True
                _pending_format = "cog"
            else:
                logger.info(f"Scout: Asset {asset_id} requires COG conversion.")
                report.suggested_status = AssetStatus.PROCESSING

    elif effective_kind == AssetKind.VECTOR:
        vector_issues: list[ScoutValidationIssue] = []
        vector_issues.extend(validate_vector_readability(metadata=metadata, cloud_uri=cloud_uri))

        retryable_issue = next((issue for issue in vector_issues if issue.retryable_error), None)
        if retryable_issue is not None:
            logger.warning(
                f"Scout: Vector {asset_id} unreadable — {metadata.get('error') or 'No readable layers found in file.'}"
            )
            # Transiently unavailable right after upload — Celery retries with backoff.
            raise IOError(retryable_issue.retryable_error)

        if vector_issues:
            logger.warning(
                f"Scout: Vector {asset_id} unreadable — {metadata.get('error') or 'No readable layers found in file.'}"
            )
            validation = build_validation_result(
                metadata=metadata,
                default_status=AssetStatus.FAILED,
                issues=vector_issues,
            )
            report = ScoutReport(
                metadata=validation.metadata,
                suggested_status=validation.suggested_status,
                blocking_issues=validation.blocking_issues,
            )
            if apply_changes:
                await update_status_fn(
                    asset_id=asset.id,
                    status=AssetStatus.FAILED,
                    db=db,
                    metadata=report.metadata,
                    blocking_issues=report.blocking_issues or [],
                )
                await db.commit()
            return report
        first_layer = (metadata.get("layers") or [{}])[0]
        vector_crs = metadata.get("crs") or first_layer.get("crs")
        vector_issues = []
        if not settings.ai.skip_crs_validation:
            vector_issues.extend(validate_missing_vector_crs(vector_crs=vector_crs))

        if vector_issues:
            logger.warning(f"Scout: Vector {asset_id} has no CRS — waiting for user CRS assignment")
            metadata = apply_catalog_handoff(metadata, vector_issues, kind=AssetKind.VECTOR)
            validation = build_validation_result(
                metadata=metadata,
                default_status=AssetStatus.PROCESSING,
                issues=vector_issues,
            )
            report = ScoutReport(
                metadata=validation.metadata,
                suggested_status=validation.suggested_status,
                blocking_issues=validation.blocking_issues,
            )
        else:
            logger.info(f"Scout: Vector asset {asset_id} set to PROCESSING for tiling.")
            report.suggested_status = AssetStatus.PROCESSING
            if primary_file.file_format == "parquet":
                _pending_format = "geoparquet"

    if apply_changes:
        await update_status_fn(
            asset_id=asset.id,
            status=report.suggested_status or asset.status,
            db=db,
            metadata=report.metadata,
            blocking_issues=report.blocking_issues or [],
        )

        if _pending_format:
            primary_file.file_format = _pending_format

        if report.is_already_optimized:
            # Promote original → data: the file IS the canonical COG, no preprocess will run.
            primary_file.purpose = "data"
            # Purge any sidecars now — consume_and_clear_originals won't run without a preprocess task.
            sidecar_files = [f for f in asset.files if f.purpose == "sidecar" and f.deleted_at is None]
            if sidecar_files:
                from datetime import datetime, timezone
                from app.models.files import AssetFileStatus
                from app.services.storage.factory import get_storage_provider

                sp = get_storage_provider()
                now = datetime.now(timezone.utc)
                for sf in sidecar_files:
                    if sf.storage_path:
                        try:
                            await sp.delete_file(settings.storage.gcs_bucket, sf.storage_path)
                        except Exception as e:
                            logger.warning(f"Scout: failed to purge sidecar {sf.storage_path}: {e}")
                    sf.deleted_at = now
                    sf.status = AssetFileStatus.PURGED
                    db.add(sf)
                logger.info(f"Scout: Purged {len(sidecar_files)} sidecar(s) for already-optimized asset {asset_id}")

        if file_metadata:
            from app.services.assets.semantics import normalize_file_metadata

            merged = {**(primary_file.metadata_ or {}), **file_metadata}
            primary_file.metadata_ = normalize_file_metadata(merged)

        db.add(asset)
        await db.commit()
        logger.info(f"Scout: Changes applied and committed for {asset_id}")

    return report
