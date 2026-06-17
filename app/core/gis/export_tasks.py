"""Export system tasks — format-converts assets to consumer files via GDAL."""

import re
import zipfile
from pathlib import Path
from uuid import UUID

from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.core.logging import logger
from app.sdk import AssetID, context


def _report_phase(message: str, percent: float | None = None) -> None:
    if context.is_initialized():
        context.report_progress(str(message or "").strip() or "Working...", percent=percent)


def _zip_files(files: list[Path], zip_path: Path) -> Path:
    """Zip a list of files into a single archive, using only filenames (no directory nesting)."""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(f, f.name)
    return zip_path


def _zip_directory(root_dir: Path, zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(root_dir.rglob("*")):
            if item.is_file():
                zf.write(item, item.relative_to(root_dir.parent))
    return zip_path


def _safe_gdb_layer_name(value: str | None, fallback: str) -> str:
    raw = str(value or fallback or "layer").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"layer_{cleaned or fallback}"
    return cleaned[:120]


def _safe_gdb_dataset_name(value: str | None) -> str | None:
    raw = str(value or "").replace("\\", "/").strip("/")
    if not raw:
        return None
    return _safe_gdb_layer_name(raw.split("/")[-1], "dataset")


def _filegdb_vector_write_supported() -> bool:
    from osgeo import ogr

    driver = ogr.GetDriverByName("OpenFileGDB")
    if driver is None:
        return False
    create_datasource_cap = getattr(ogr, "ODrCCreateDataSource", "CreateDataSource")
    delete_datasource_cap = getattr(ogr, "ODrCDeleteDataSource", "DeleteDataSource")
    return bool(
        driver.TestCapability(create_datasource_cap)
        or driver.TestCapability(delete_datasource_cap)
    )


def _export_filegdb_container(
    *,
    session_id: str,
    asset_id: str,
    export_id: str,
) -> ToolResult:
    """Rebuild ready vector/table FileGDB children into a new FileGDB ZIP export."""
    import tempfile

    from osgeo import gdal
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.config import settings
    from app.models.files import Asset, AssetFileStatus, AssetStatus
    from app.services.database import database_service
    from app.services.storage.factory import get_storage_provider
    from app.utils.general import run_async

    async def _load_container_children():
        async with database_service.get_session_maker() as db:
            result_parent = await db.execute(
                select(Asset)
                .where(Asset.id == UUID(str(asset_id)))
                .options(selectinload(Asset.files))
            )
            parent = result_parent.scalars().first()
            if parent is None:
                return None, []
            result = await db.execute(
                select(Asset)
                .where(
                    Asset.container_asset_id == parent.id,
                    Asset.session_id == parent.session_id,
                    Asset.status == AssetStatus.READY,
                    Asset.deleted_at.is_(None),
                )
                .options(selectinload(Asset.files))
                .order_by(Asset.name.asc())
            )
            return parent, list(result.scalars().all())

    parent, children = run_async(_load_container_children())
    if parent is None:
        return ToolResult(message=f"Container asset {asset_id} not found", status="FAILURE", failure_code="ASSET_NOT_FOUND")
    if not _filegdb_vector_write_supported():
        return ToolResult(
            message="This GDAL runtime can read FileGDB data but cannot rebuild a writable FileGDB package.",
            status="FAILURE",
            failure_code="GDB_REBUILD_NOT_SUPPORTED",
            payload={
                "supported_child_kinds": [],
                "unsupported_child_kinds": ["vector", "tabular", "raster", "metadata_only", "advanced_gdb_object"],
            },
        )

    parent_original = parent.original or next(
        (
            file for file in parent.live_files
            if file.purpose == "original"
            and file.status == AssetFileStatus.ACTIVE
            and file.storage_path
        ),
        None,
    )
    if parent_original is None:
        return ToolResult(
            message="The original uploaded GDB ZIP is required to rebuild a full updated GDB package.",
            status="FAILURE",
            failure_code="GDB_ORIGINAL_PACKAGE_NOT_FOUND",
        )

    _report_phase("Collecting ready GDB children...", 10)
    writable_children = []
    skipped = []
    for child in children:
        meta = child.metadata_ or {}
        if child.kind not in {"vector", "tabular"}:
            skipped.append({"asset_id": str(child.id), "name": child.name, "reason": f"{child.kind}_rebuild_not_supported"})
            continue
        data_file = child.geoparquet or next(
            (
                file for file in child.live_files
                if file.purpose == "data"
                and file.status == AssetFileStatus.ACTIVE
                and file.file_format in {"geoparquet", "parquet", "csv"}
            ),
            None,
        )
        if data_file is None:
            skipped.append({"asset_id": str(child.id), "name": child.name, "reason": "no_supported_data_file"})
            continue
        raw_layer_name = str(meta.get("source_layer_name") or meta.get("source_display_name") or child.name or "").strip()
        layer_name = _safe_gdb_layer_name(raw_layer_name, str(child.id))
        feature_dataset = _safe_gdb_dataset_name(meta.get("source_group_path"))
        writable_children.append((child, data_file, layer_name, feature_dataset))

    from app.services.gis.containers.secure_zip import extract_single_container_dir

    storage = get_storage_provider()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        original_zip = tmp / (Path(parent_original.filename or "original.gdb.zip").name or "original.gdb.zip")
        _report_phase("Downloading original GDB package...", 15)
        run_async(
            storage.download_file_to_path(
                settings.storage.gcs_bucket,
                parent_original.storage_path,
                str(original_zip),
            )
        )

        _report_phase("Preparing original GDB package...", 25)
        extraction = extract_single_container_dir(
            original_zip,
            tmp / "extracted",
            required_suffix=".gdb",
        )
        gdb_path = extraction.root_path
        seen_layer_names: set[str] = set()

        for index, (child, data_file, layer_name, feature_dataset) in enumerate(writable_children, start=1):
            pct = 25 + (index / max(len(writable_children), 1)) * 45
            _report_phase(f"Writing {layer_name}...", pct)
            unique_layer_name = layer_name
            suffix = 2
            while unique_layer_name.lower() in seen_layer_names:
                unique_layer_name = _safe_gdb_layer_name(f"{layer_name}_{suffix}", str(child.id))
                suffix += 1
            seen_layer_names.add(unique_layer_name.lower())

            source_path = tmp / f"{child.id}_{Path(data_file.filename).name}"
            run_async(
                storage.download_file_to_path(
                    settings.storage.gcs_bucket,
                    data_file.storage_path,
                    str(source_path),
                )
            )
            layer_creation_options = []
            if feature_dataset:
                layer_creation_options.append(f"FEATURE_DATASET={feature_dataset}")
            result_ds = gdal.VectorTranslate(
                str(gdb_path),
                str(source_path),
                format="OpenFileGDB",
                accessMode="overwrite",
                layerName=unique_layer_name,
                layerCreationOptions=layer_creation_options,
            )
            if result_ds is None:
                return ToolResult(
                    message=f"Failed to write '{child.name}' into rebuilt FileGDB.",
                    status="FAILURE",
                    failure_code="GDB_REBUILD_WRITE_FAILED",
                    payload={"child_asset_id": str(child.id), "skipped": skipped},
                )
            result_ds = None

        _report_phase("Packaging updated GDB...", 75)
        zip_path = tmp / f"{gdb_path.stem}.zip"
        _zip_directory(gdb_path, zip_path)
        gcs_key = f"sessions/{session_id}/exports/{asset_id}/{export_id}.zip"

        _report_phase("Uploading updated GDB...", 85)
        run_async(
            storage.upload_file_from_path(
                source_path=str(zip_path),
                bucket=settings.storage.gcs_bucket,
                key=gcs_key,
            )
        )
        size_bytes = zip_path.stat().st_size

    _report_phase("Updated GDB ready.", 100)
    return ToolResult(
        message="Updated GDB export ready.",
        payload={
            "export_id": export_id,
            "storage_path": gcs_key,
            "size_bytes": size_bytes,
            "rebuilt_child_count": len(writable_children),
            "skipped": skipped,
            "preserved_original_package": True,
            "preserved_rasters_and_advanced_objects": True,
        },
    )


@internal_tool(is_background=True, expose_to_agent=False, type="workflow")
def export_asset(
    session_id: str,
    asset_id: AssetID,
    export_id: str,
    requested_format: str,
    target_crs: str | None = None,
):
    """Export an asset to a consumer format (GeoTIFF, PNG, JPG, GeoJSON, Shapefile, KML) using GDAL.

    Downloads the native data file locally, converts with GDAL, zips when needed,
    uploads to GCS, and marks the Export record as ready.
    """
    import tempfile

    from app.constants.assets import AssetKind
    from app.constants.formats import get_format
    from app.core.agents.tools.asset_access import resolve_asset
    from app.core.config import settings
    from app.services.storage.factory import get_storage_provider
    from app.utils.general import run_async

    logger.info(f"export_asset: starting asset={asset_id} export={export_id} format={requested_format}")

    try:
        # 1. Resolve format config
        fmt = get_format(requested_format)
        if fmt is None:
            return ToolResult(
                message=f"Unsupported export format: {requested_format}",
                status="FAILURE",
                failure_code="INVALID_FORMAT",
            )

        # 2. Resolve asset
        asset = resolve_asset(asset_id)
        if asset is None:
            return ToolResult(
                message=f"Asset {asset_id} not found",
                status="FAILURE",
                failure_code="ASSET_NOT_FOUND",
            )

        if requested_format == "filegdb":
            return _export_filegdb_container(
                session_id=session_id,
                asset_id=str(asset_id),
                export_id=export_id,
            )

        if not fmt.supports_kind(asset.kind):
            return ToolResult(
                message=f"Format '{requested_format}' does not support {asset.kind} assets",
                status="FAILURE",
                failure_code="INVALID_FORMAT",
            )

        if fmt.force_wgs84:
            target_crs = "EPSG:4326"

        # 3. Download source file
        _report_phase("Downloading source file...", 10)
        source_path = asset.local_path()
        if not source_path or not Path(source_path).exists():
            return ToolResult(
                message="Source file not available for export",
                status="FAILURE",
                failure_code="SOURCE_NOT_FOUND",
            )

        from app.services.assets.naming import derive_asset_display_name
        asset_name = derive_asset_display_name(asset.name) or asset.name or "export"

        # 4. Convert
        _report_phase(f"Converting to {requested_format.upper()}...", 30)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            if asset.kind == AssetKind.RASTER:
                from app.services.gis.raster.export import export_raster_to_format
                # PNG and JPEG are delivered as .zip archives, but GDAL needs the image extension
                if requested_format == "png":
                    primary_ext = ".png"
                elif requested_format in ("jpeg", "jpg"):
                    primary_ext = ".jpg"
                else:
                    primary_ext = fmt.export_extension
                output_path = tmp / f"{asset_name}{primary_ext}"
                output_files = export_raster_to_format(
                    cog_path=Path(source_path),
                    output_path=output_path,
                    format_config=fmt,
                    target_crs=target_crs,
                    report_progress=_report_phase,
                    progress_start=30.0,
                    progress_end=75.0,
                )
            elif asset.kind == AssetKind.TABULAR:
                from app.services.gis.tabular.export import export_tabular_to_format

                output_path = tmp / f"{asset_name}{fmt.export_extension or fmt.primary_extension}"
                output_files = export_tabular_to_format(
                    source_path=Path(source_path),
                    output_path=output_path,
                    format_config=fmt,
                    report_progress=_report_phase,
                    progress_start=30.0,
                    progress_end=75.0,
                )
            else:
                from app.services.gis.vector.export import export_vector_to_format
                output_files = export_vector_to_format(
                    source_path=Path(source_path),
                    output_dir=tmp,
                    asset_name=asset_name,
                    format_config=fmt,
                    target_crs=target_crs,
                    report_progress=_report_phase,
                    progress_start=30.0,
                    progress_end=75.0,
                )

            # 5. Zip if needed
            if fmt.is_archive:
                _report_phase("Packaging files...", 75)
                zip_path = tmp / f"{asset_name}.zip"
                _zip_files(output_files, zip_path)
                upload_path = zip_path
            else:
                upload_path = output_files[0]

            # 6. Upload to GCS
            _report_phase("Uploading export...", 80)
            gcs_key = f"sessions/{session_id}/exports/{asset_id}/{export_id}{fmt.export_extension}"
            storage = get_storage_provider()
            run_async(
                storage.upload_file_from_path(
                    source_path=str(upload_path),
                    bucket=settings.storage.gcs_bucket,
                    key=gcs_key,
                )
            )
            size_bytes = upload_path.stat().st_size

        _report_phase("Export ready.", 100)
        logger.info(f"export_asset: done export={export_id} → {gcs_key} ({size_bytes} bytes)")

        return ToolResult(
            message="Export ready.",
            payload={"export_id": export_id, "storage_path": gcs_key, "size_bytes": size_bytes},
        )

    except Exception as e:
        logger.error(f"export_asset: failed export={export_id}: {e}", exc_info=True)

        return ToolResult(
            message=f"Export failed: {str(e)}",
            status="FAILURE",
            failure_code="EXPORT_FAILED",
            error_details={"user_message": "Export failed. Please try again or contact support."},
        )
