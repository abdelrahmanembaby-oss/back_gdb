"""Preprocess FileGDB, NetCDF, and Zarr containers into catalog child assets."""

from __future__ import annotations

import csv
import html
import json
import mimetypes
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET

import pyogrio
from osgeo import gdal, ogr

from app.constants.assets import (
    ASSET_BLOCKING_ISSUE_MISSING_CRS,
    AssetKind,
    make_blocking_issue,
)
from app.models.files import AssetStatus
from app.core.execution.base import DataValidationError
from app.core.logging import logger
from app.services.gis.containers.secure_zip import extract_single_container_dir
from app.services.gis.raster.pipeline import preprocess_raster_asset
from app.services.gis.tabular.metadata import extract_tabular_metadata
from app.services.gis.vector.crs import normalize_crs, reproject_bounds_to_wgs84
from app.services.gis.vector.pipeline import preprocess_vector_asset
from app.services.gis.vector.source_info import read_vector_layer_info
from app.services.assets.semantics import ASSET_ROLE_CONTAINER_CHILD
from app.utils.file_handling import sanitize_filename
from app.utils.schema import normalize_schema_types
from app.utils.serialization import sanitize_json_payload

FILEGDB_DRIVER = "OpenFileGDB"
FILEGDB_LIST_ALL_TABLES_OPTION = "LIST_ALL_TABLES=YES"
EMBEDDED_VECTOR_EXTENSIONS = {
    ".dbf",
    ".fgb",
    ".flatgeobuf",
    ".geojson",
    ".gml",
    ".gpkg",
    ".kml",
    ".shp",
}
EMBEDDED_RASTER_EXTENSIONS = {
    ".asc",
    ".bil",
    ".cog",
    ".dem",
    ".dt0",
    ".dt1",
    ".dt2",
    ".grd",
    ".img",
    ".jp2",
    ".j2k",
    ".nc",
    ".tif",
    ".tiff",
    ".vrt",
}
LOOSE_FILEGDB_PACKAGE_EXTENSIONS = (
    EMBEDDED_VECTOR_EXTENSIONS
    | EMBEDDED_RASTER_EXTENSIONS
    | {
        ".ain",
        ".aih",
        ".aux",
        ".cpg",
        ".fix",
        ".ovr",
        ".prj",
        ".qpj",
        ".rrd",
        ".sbn",
        ".sbx",
        ".shx",
        ".tfw",
        ".tifw",
        ".wld",
    }
)
LOOSE_FILEGDB_PACKAGE_SUFFIXES = (".aux.xml",)
FILEGDB_RASTER_INTERNAL_TABLE_PREFIXES = (
    "fras_aux_",
    "fras_blk_",
    "fras_bnd_",
    "fras_ras_",
)
POINT_GEOMETRY_TYPES = {"point", "multipoint"}
LINE_GEOMETRY_TYPES = {
    "linestring",
    "multilinestring",
    "linearring",
    "compoundcurve",
    "circularstring",
    "multicurve",
}
POLYGON_GEOMETRY_TYPES = {
    "polygon",
    "multipolygon",
    "curvepolygon",
    "multisurface",
    "polyhedralsurface",
    "tin",
    "triangle",
}


@dataclass
class ContainerPreprocessResult:
    artifacts: list[dict[str, Any]]
    parent_metadata: dict[str, Any]


def preprocess_container_asset(
    *,
    file_path: Path,
    optimized_dir: Path,
    parent_asset_id: str,
    parent_name: str,
    container_type: str,
    report_progress: Callable[[str, float], None] | None = None,
) -> ContainerPreprocessResult:
    """Discover a structured container and emit artifacts for usable children."""
    report = report_progress or _noop_report
    container_type = str(container_type or "").lower()
    started_at = time.monotonic()
    work_dir = optimized_dir / f"{sanitize_filename(parent_name) or parent_asset_id}_container"
    work_dir.mkdir(parents=True, exist_ok=True)

    report("Inspecting container...", 8)
    if container_type == "filegdb":
        result = _preprocess_filegdb_zip(
            zip_path=file_path,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            parent_name=parent_name,
            report_progress=report,
        )
    elif container_type == "netcdf":
        result = _preprocess_raster_container(
            source_path=file_path,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            parent_name=parent_name,
            container_type="netcdf",
            report_progress=report,
        )
    elif container_type == "zarr":
        extraction = extract_single_container_dir(
            file_path,
            work_dir / "extracted",
            required_suffix=".zarr",
        )
        result = _preprocess_raster_container(
            source_path=extraction.root_path,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            parent_name=parent_name,
            container_type="zarr",
            report_progress=report,
            extraction_metadata={
                "zip_entry_count": extraction.entry_count,
                "zip_uncompressed_bytes": extraction.uncompressed_bytes,
            },
        )
    else:
        raise DataValidationError(f"Unsupported structured container type: {container_type}")

    result.parent_metadata["container_processing_elapsed_ms"] = round(
        (time.monotonic() - started_at) * 1000,
        2,
    )
    report("Container ready.", 100)
    return result


def preprocess_filegdb_child_asset(
    *,
    parent_zip_path: Path,
    optimized_dir: Path,
    parent_asset_id: str,
    child_asset_id: str,
    child_name: str,
    child_metadata: dict[str, Any],
    source_crs_override: str,
    report_progress: Callable[[str, float], None] | None = None,
) -> ContainerPreprocessResult:
    """Reprocess one FileGDB child after the user supplies missing CRS."""
    report = report_progress or _noop_report
    work_dir = optimized_dir / f"{sanitize_filename(child_name) or child_asset_id}_container_child"
    work_dir.mkdir(parents=True, exist_ok=True)

    report("Preparing geodatabase layer...", 8)
    extraction = extract_single_container_dir(
        parent_zip_path,
        work_dir / "extracted",
        required_suffix=".gdb",
    )
    source_layer_name = str(
        child_metadata.get("source_layer_name")
        or child_metadata.get("source_display_name")
        or child_name
    )
    source_name = str(child_metadata.get("source_display_name") or child_name)
    layer = {
        **child_metadata,
        "name": source_name,
        "source_display_name": source_name,
        "source_layer_name": source_layer_name,
        "crs": source_crs_override,
        "is_spatial": True,
        "processing_status": "discovered",
        "_source_driver": FILEGDB_DRIVER,
    }

    is_raster_child = bool(
        child_metadata.get("source_subdataset_name")
        or "raster" in str(child_metadata.get("gdb_item_type") or "").lower()
        or "mosaic" in str(child_metadata.get("gdb_item_type") or "").lower()
    )
    if is_raster_child:
        artifacts, item = _process_raster_child(
            source_path=extraction.root_path,
            subdataset_name=(
                child_metadata.get("source_subdataset_name")
                or child_metadata.get("subdataset_name")
            ),
            source_name=source_name,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            source_container_type="filegdb",
            source_metadata={
                **child_metadata,
                "crs": source_crs_override,
                "processing_status": "discovered",
            },
            child_id=child_asset_id,
            source_crs_override=source_crs_override,
        )
    else:
        artifacts, item = _process_vector_child(
            container_path=extraction.root_path,
            layer=layer,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            source_container_type="filegdb",
            source_driver=FILEGDB_DRIVER,
            child_id=child_asset_id,
            source_crs_override=source_crs_override,
            report_progress=report_progress,
        )
    parent_metadata = _build_parent_metadata(
        container_type="filegdb",
        source_filename=parent_zip_path.name,
        manifest=[item],
        extra={
            "gdb_name": extraction.root_path.name,
            "zip_entry_count": extraction.entry_count,
            "zip_uncompressed_bytes": extraction.uncompressed_bytes,
            "container_reprocess_child_asset_id": child_asset_id,
        },
    )
    report("Layer ready.", 100)
    return ContainerPreprocessResult(artifacts=artifacts, parent_metadata=parent_metadata)


def merge_container_child_manifest_item(
    parent_metadata: dict[str, Any],
    child_item: dict[str, Any],
) -> dict[str, Any]:
    """Build a parent metadata patch after one container child is reprocessed."""
    if not isinstance(child_item, dict) or not child_item.get("asset_id"):
        return {}

    raw_manifest = parent_metadata.get("container_manifest") if isinstance(parent_metadata, dict) else []
    manifest = [
        dict(item)
        for item in raw_manifest
        if isinstance(item, dict)
    ]
    child_asset_id = str(child_item.get("asset_id"))
    child_layer_name = str(child_item.get("source_layer_name") or "")
    child_subdataset_name = str(child_item.get("source_subdataset_name") or "")
    replaced = False
    next_manifest: list[dict[str, Any]] = []
    for item in manifest:
        same_asset = str(item.get("asset_id") or "") == child_asset_id
        same_layer = child_layer_name and str(item.get("source_layer_name") or "") == child_layer_name
        same_subdataset = (
            child_subdataset_name
            and str(item.get("source_subdataset_name") or "") == child_subdataset_name
        )
        if same_asset or same_layer or same_subdataset:
            next_manifest.append(dict(child_item))
            replaced = True
        else:
            next_manifest.append(item)
    if not replaced:
        next_manifest.append(dict(child_item))

    counts_patch = _container_manifest_counts(next_manifest)
    return sanitize_json_payload({
        "container_manifest": next_manifest,
        **counts_patch,
    })


def _preprocess_filegdb_zip(
    *,
    zip_path: Path,
    work_dir: Path,
    parent_asset_id: str,
    parent_name: str,
    report_progress: Callable[[str, float], None],
) -> ContainerPreprocessResult:
    extraction = extract_single_container_dir(
        zip_path,
        work_dir / "extracted",
        required_suffix=".gdb",
    )
    gdb_path = extraction.root_path
    if not gdb_path.exists() or not gdb_path.is_dir():
        raise DataValidationError("The uploaded ZIP does not contain a readable .gdb folder.")

    report_progress("Discovering geodatabase layers...", 15)
    native_vector_layers = _discover_filegdb_layers(gdb_path)
    filegdb_metadata = _extract_filegdb_metadata(gdb_path)
    if not _is_readable_filegdb(native_vector_layers, filegdb_metadata):
        raise DataValidationError("The .gdb folder was not recognized as a readable File Geodatabase.")
    native_vector_layers = _apply_filegdb_catalog_metadata(native_vector_layers, filegdb_metadata)
    catalog_metadata_layers = _catalog_metadata_only_layers(native_vector_layers, filegdb_metadata)
    ignored_package_files = _discover_ignored_filegdb_package_files(gdb_path)
    if ignored_package_files:
        logger.info(
            "filegdb_ignored_loose_package_files",
            gdb=str(gdb_path),
            count=len(ignored_package_files),
            files=[item.get("path") for item in ignored_package_files[:50]],
        )
    raster_sources = _discover_raster_sources(gdb_path)
    catalog_metadata_layers = _filter_catalog_metadata_replaced_by_rasters(
        catalog_metadata_layers,
        raster_sources,
    )
    vector_layers = native_vector_layers + catalog_metadata_layers
    if not vector_layers and not raster_sources:
        raise DataValidationError("The .gdb folder was not recognized as a readable File Geodatabase.")

    artifacts: list[dict[str, Any]] = []
    manifest: list[dict[str, Any]] = []
    total = max(len(vector_layers) + len(raster_sources), 1)
    processed = 0

    for layer in vector_layers:
        processed += 1
        pct = 15 + (processed / total) * 75
        layer_name = str(layer.get("name") or "layer")
        report_progress(f"Preparing {layer_name}...", pct)
        source_path = _source_path_from_item(layer, fallback=gdb_path)
        source_driver = layer.get("_source_driver")
        if layer.get("processing_capability") == "metadata_only":
            child_artifacts, item = _process_metadata_child(
                layer=layer,
                container_path=source_path,
                work_dir=work_dir,
                parent_asset_id=parent_asset_id,
                source_container_type="filegdb",
            )
        elif layer.get("is_spatial"):
            child_artifacts, item = _process_vector_child(
                container_path=source_path,
                layer=layer,
                work_dir=work_dir,
                parent_asset_id=parent_asset_id,
                source_container_type="filegdb",
                source_driver=str(source_driver) if source_driver else None,
                report_progress=report_progress,
            )
        else:
            child_artifacts, item = _process_table_child(
                container_path=source_path,
                layer=layer,
                work_dir=work_dir,
                parent_asset_id=parent_asset_id,
                source_container_type="filegdb",
                source_driver=str(source_driver) if source_driver else None,
            )
        artifacts.extend(child_artifacts)
        manifest.append(item)

    for raster in raster_sources:
        processed += 1
        pct = 15 + (processed / total) * 75
        raster_name = str(raster.get("name") or "raster")
        report_progress(f"Preparing {raster_name}...", pct)
        child_artifacts, item = _process_raster_child(
            source_path=_source_path_from_item(raster, fallback=gdb_path),
            subdataset_name=raster.get("subdataset_name"),
            source_name=raster_name,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            source_container_type="filegdb",
            source_metadata=raster,
        )
        artifacts.extend(child_artifacts)
        manifest.append(item)

    parent_metadata = _build_parent_metadata(
        container_type="filegdb",
        source_filename=zip_path.name,
        manifest=manifest,
        extra={
            "gdb_name": gdb_path.name,
            "zip_entry_count": extraction.entry_count,
            "zip_uncompressed_bytes": extraction.uncompressed_bytes,
            "vector_layer_count": len([layer for layer in vector_layers if layer.get("is_spatial")]),
            "table_layer_count": len([
                layer for layer in vector_layers
                if not layer.get("is_spatial") and layer.get("processing_capability") != "metadata_only"
            ]),
            "gdb_metadata_table_count": len([
                layer for layer in vector_layers
                if layer.get("processing_capability") == "metadata_only"
            ]),
            "raster_layer_count": len(raster_sources),
            "filegdb_feature_class_count": len([
                layer for layer in native_vector_layers
                if layer.get("is_spatial") and layer.get("processing_capability") != "metadata_only"
            ]),
            "filegdb_catalog_metadata_count": len(catalog_metadata_layers),
            "embedded_vector_layer_count": 0,
            "embedded_raster_layer_count": 0,
            "ignored_package_file_count": len(ignored_package_files),
            "ignored_package_files": ignored_package_files,
            "ignored_package_file_reason": "not_registered_filegdb_content",
            "container_warnings": _container_warnings(
                manifest=manifest,
                ignored_package_files=ignored_package_files,
            ),
            "filegdb_metadata": filegdb_metadata,
            "container_hierarchy_groups": filegdb_metadata.get("hierarchy_groups", []),
            "container_raster_support": _summarize_filegdb_raster_support(
                manifest,
                raster_sources,
                catalog_metadata_layers,
            ),
            "container_runtime_capabilities": _filegdb_runtime_capabilities(),
            "container_rebuild_support": _filegdb_rebuild_support_metadata(),
        },
    )
    return ContainerPreprocessResult(artifacts=artifacts, parent_metadata=parent_metadata)


def _is_readable_filegdb(
    native_layers: list[dict[str, Any]],
    filegdb_metadata: dict[str, Any],
) -> bool:
    if native_layers:
        return True
    if not isinstance(filegdb_metadata, dict):
        return False
    for key in ("items", "item_types", "relationships", "spatial_refs", "hierarchy_groups"):
        value = filegdb_metadata.get(key)
        if isinstance(value, list) and value:
            return True
    return False


def _preprocess_raster_container(
    *,
    source_path: Path,
    work_dir: Path,
    parent_asset_id: str,
    parent_name: str,
    container_type: str,
    report_progress: Callable[[str, float], None],
    extraction_metadata: dict[str, Any] | None = None,
) -> ContainerPreprocessResult:
    raster_sources = _discover_raster_sources(source_path)
    if not raster_sources:
        raster_sources = _discover_single_raster_source(source_path)
    if not raster_sources:
        raise DataValidationError(f"No usable raster variables were found in this {container_type} dataset.")

    artifacts: list[dict[str, Any]] = []
    manifest: list[dict[str, Any]] = []
    total = max(len(raster_sources), 1)
    for index, raster in enumerate(raster_sources, start=1):
        raster_name = str(raster.get("name") or f"{container_type}_variable_{index}")
        report_progress(f"Preparing {raster_name}...", 15 + (index / total) * 75)
        child_artifacts, item = _process_raster_child(
            source_path=source_path,
            subdataset_name=raster.get("subdataset_name"),
            source_name=raster_name,
            work_dir=work_dir,
            parent_asset_id=parent_asset_id,
            source_container_type=container_type,
            source_metadata=raster,
        )
        artifacts.extend(child_artifacts)
        manifest.append(item)

    parent_metadata = _build_parent_metadata(
        container_type=container_type,
        source_filename=Path(parent_name).name,
        manifest=manifest,
        extra={
            "variable_count": len(raster_sources),
            **(extraction_metadata or {}),
        },
    )
    return ContainerPreprocessResult(artifacts=artifacts, parent_metadata=parent_metadata)


def _extract_filegdb_metadata(gdb_path: Path) -> dict[str, Any]:
    """Extract user-facing metadata summaries from FileGDB system tables if readable."""
    items = _read_filegdb_table_records(gdb_path, "GDB_Items", max_features=5000)
    item_types = _read_filegdb_table_records(gdb_path, "GDB_ItemTypes", max_features=1000)
    relationships = _read_filegdb_table_records(gdb_path, "GDB_ItemRelationships", max_features=5000)
    spatial_refs = _read_filegdb_table_records(gdb_path, "GDB_SpatialRefs", max_features=500)

    type_names_by_id = _catalog_type_names_by_id(item_types)
    item_summaries = [_catalog_item_summary(item, type_names_by_id) for item in items]
    item_summaries = [item for item in item_summaries if item]

    hierarchy_groups = _catalog_hierarchy_groups(item_summaries)
    subtype_items = [
        item for item in item_summaries
        if "subtype" in str(item.get("type_name") or item.get("definition") or "").lower()
    ]
    feature_class_subtypes = _filegdb_subtype_summaries(items, type_names_by_id)
    subtypes = feature_class_subtypes + subtype_items
    domains = _filegdb_domain_summaries(items, type_names_by_id)
    field_domain_bindings = _filegdb_field_domain_bindings(items, type_names_by_id, domains)
    subtypes = _enrich_subtype_domain_overrides(subtypes, domains)
    domains = _mark_domain_usage(domains, field_domain_bindings, subtypes)
    relationship_summaries = _relationship_summaries(relationships, item_summaries, type_names_by_id)
    attachments = _attachment_summaries(item_summaries, relationship_summaries)

    return sanitize_json_payload({
        "items": item_summaries,
        "item_types": [
            _select_record_fields(row, ["UUID", "Name", "ParentTypeID"])
            for row in item_types
        ],
        "relationships": relationship_summaries,
        "domains": domains,
        "field_domain_bindings": field_domain_bindings,
        "subtypes": subtypes,
        "attachments": attachments,
        "spatial_refs": [
            _select_record_fields(row, ["SRTEXT", "AUTH_NAME", "AUTH_SRID", "SRID", "Name"])
            for row in spatial_refs
        ],
        "hierarchy_groups": hierarchy_groups,
    })


def _read_filegdb_table_records(gdb_path: Path, layer_name: str, *, max_features: int) -> list[dict[str, Any]]:
    try:
        df = pyogrio.read_dataframe(
            str(gdb_path),
            layer=layer_name,
            read_geometry=False,
            max_features=max_features,
        )
    except Exception as exc:
        logger.debug(
            "filegdb_system_table_pyogrio_read_failed",
            gdb=str(gdb_path),
            layer=layer_name,
            error=str(exc),
        )
        return _read_filegdb_table_records_with_ogr(
            gdb_path,
            layer_name,
            max_features=max_features,
        )
    try:
        return sanitize_json_payload(df.fillna("").to_dict(orient="records"))
    except Exception:
        return []


def _read_filegdb_table_records_with_ogr(
    gdb_path: Path,
    layer_name: str,
    *,
    max_features: int,
) -> list[dict[str, Any]]:
    try:
        dataset = gdal.OpenEx(
            str(gdb_path),
            gdal.OF_VECTOR,
            allowed_drivers=[FILEGDB_DRIVER],
            open_options=[FILEGDB_LIST_ALL_TABLES_OPTION],
        )
    except Exception as exc:
        logger.debug(
            "filegdb_system_table_ogr_open_failed",
            gdb=str(gdb_path),
            layer=layer_name,
            error=str(exc),
        )
        return []
    if dataset is None:
        return []

    try:
        layer = dataset.GetLayerByName(layer_name)
        if layer is None:
            logger.debug(
                "filegdb_system_table_ogr_layer_missing",
                gdb=str(gdb_path),
                layer=layer_name,
            )
            return []

        definition = layer.GetLayerDefn()
        field_names = [
            definition.GetFieldDefn(index).GetName()
            for index in range(definition.GetFieldCount())
        ]
        records: list[dict[str, Any]] = []
        layer.ResetReading()
        for index, feature in enumerate(layer):
            if index >= max_features:
                break
            row: dict[str, Any] = {}
            for field_name in field_names:
                try:
                    row[field_name] = feature.GetField(field_name)
                except Exception:
                    row[field_name] = None
            records.append(row)
        return sanitize_json_payload(records)
    except Exception as exc:
        logger.debug(
            "filegdb_system_table_ogr_read_failed",
            gdb=str(gdb_path),
            layer=layer_name,
            error=str(exc),
        )
        return []
    finally:
        dataset = None


def _catalog_type_names_by_id(item_types: list[dict[str, Any]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for row in item_types:
        type_id = str(row.get("UUID") or row.get("uuid") or "").strip()
        name = str(row.get("Name") or row.get("name") or "").strip()
        if type_id and name:
            result[type_id] = name
    return result


def _catalog_item_summary(item: dict[str, Any], type_names_by_id: dict[str, str]) -> dict[str, Any]:
    name = str(item.get("Name") or item.get("name") or "").strip()
    physical_name = str(item.get("PhysicalName") or item.get("physicalname") or "").strip()
    path = str(item.get("Path") or item.get("path") or "").strip()
    type_id = str(item.get("Type") or item.get("type") or "").strip()
    definition = str(item.get("Definition") or item.get("definition") or "").strip()
    if not any([name, physical_name, path, type_id]):
        return {}
    return {
        "uuid": str(item.get("UUID") or item.get("uuid") or "").strip() or None,
        "name": name or physical_name,
        "physical_name": physical_name or None,
        "path": path or None,
        "group_path": _catalog_group_path(path),
        "type_id": type_id or None,
        "type_name": type_names_by_id.get(type_id),
        "definition": definition[:2000] if definition else None,
    }


def _catalog_group_path(path: str | None) -> str | None:
    cleaned = str(path or "").replace("\\", "/").strip("/")
    if not cleaned or "/" not in cleaned:
        return None
    return "/".join(part for part in cleaned.split("/")[:-1] if part) or None


def _catalog_hierarchy_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for item in items:
        group_path = item.get("group_path")
        if not group_path:
            continue
        path = str(group_path)
        group = groups.setdefault(
            path,
            {
                "path": path,
                "name": path.split("/")[-1],
                "child_count": 0,
                "children": [],
                "type_counts": {},
            },
        )
        type_name = str(item.get("type_name") or "unknown").strip() or "unknown"
        group["child_count"] += 1
        group["type_counts"][type_name] = int(group["type_counts"].get(type_name, 0)) + 1
        group["children"].append({
            "name": item.get("name"),
            "physical_name": item.get("physical_name"),
            "type_name": item.get("type_name"),
            "path": item.get("path"),
        })
    return [
        groups[path]
        for path in sorted(groups)
    ]


def _filegdb_domain_summaries(
    items: list[dict[str, Any]],
    type_names_by_id: dict[str, str],
) -> list[dict[str, Any]]:
    domains: list[dict[str, Any]] = []
    for item in items:
        summary = _catalog_item_summary(item, type_names_by_id)
        if not summary:
            continue
        type_name = str(summary.get("type_name") or summary.get("name") or "")
        if "domain" not in type_name.lower():
            continue
        definition = str(item.get("Definition") or item.get("definition") or "").strip()
        parsed = _parse_filegdb_domain_definition(definition)
        fallback_name = summary.get("name")
        if not parsed:
            parsed = {
                "name": fallback_name,
                "type": _normalize_filegdb_domain_type(type_name),
            }
        domain_name = parsed.get("name") or fallback_name
        domain_id = summary.get("uuid") or _fallback_domain_id(domain_name)
        domains.append({
            "id": domain_id,
            "name": domain_name,
            "type": parsed.get("type") or _normalize_filegdb_domain_type(type_name),
            "esri_type": parsed.get("esri_type"),
            "source": "gdb_xml",
            "usage": "unused",
            **({
                "description": parsed.get("description")
            } if parsed.get("description") else {}),
            **({
                "values": parsed.get("values") or []
            } if (parsed.get("type") == "coded_value" or parsed.get("values") is not None) else {}),
            **({
                "min": parsed.get("min")
            } if parsed.get("min") is not None else {}),
            **({
                "max": parsed.get("max")
            } if parsed.get("max") is not None else {}),
            "type_name": summary.get("type_name"),
            "path": summary.get("path"),
        })
    return sanitize_json_payload(domains)


def _parse_filegdb_domain_definition(definition: str) -> dict[str, Any] | None:
    root = _parse_xml_definition(definition)
    if root is None:
        return None
    root_name = _xml_local_name(root.tag).lower()
    domain_name = _xml_first_text(root, {"DomainName", "Name"})
    field_type = _xml_first_text(root, {"FieldType"})
    description = _xml_first_text(root, {"Description"})
    coded_values = []
    for node in root.iter():
        if _xml_local_name(node.tag) != "CodedValue":
            continue
        code = _xml_first_direct_text(node, {"Code"})
        name = _xml_first_direct_text(node, {"Name"})
        if code in (None, "") and name in (None, ""):
            continue
        coded_values.append({
            "code": _coerce_scalar_value(code),
            "name": name,
        })
    if coded_values or "codedvalue" in root_name:
        return sanitize_json_payload({
            "name": domain_name,
            "type": "coded_value",
            "esri_type": field_type,
            "description": description,
            "values": coded_values,
        })

    min_value = _xml_first_text(root, {"MinValue", "MinimumValue", "Min", "Minimum"})
    max_value = _xml_first_text(root, {"MaxValue", "MaximumValue", "Max", "Maximum"})
    if min_value is not None or max_value is not None or "range" in root_name:
        return sanitize_json_payload({
            "name": domain_name,
            "type": "range",
            "esri_type": field_type,
            "description": description,
            "min": _coerce_scalar_value(min_value),
            "max": _coerce_scalar_value(max_value),
        })
    return None


def _filegdb_field_domain_bindings(
    items: list[dict[str, Any]],
    type_names_by_id: dict[str, str],
    domains: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    domain_by_name = _domain_lookup_by_name(domains)
    bindings: list[dict[str, Any]] = []
    for item in items:
        summary = _catalog_item_summary(item, type_names_by_id)
        if not summary:
            continue
        type_name = str(summary.get("type_name") or "").lower()
        if "feature class" not in type_name and "table" not in type_name:
            continue
        root = _parse_xml_definition(str(item.get("Definition") or item.get("definition") or ""))
        if root is None:
            continue
        for field in _parse_filegdb_field_infos(root):
            domain_name = field.get("domain_name")
            if not domain_name:
                continue
            domain = domain_by_name.get(str(domain_name).lower())
            binding = {
                "source_layer_name": summary.get("name"),
                "source_physical_name": summary.get("physical_name"),
                "source_path": summary.get("path"),
                "source_group_path": summary.get("group_path"),
                "source_uuid": summary.get("uuid"),
                "field_name": field.get("name"),
                "domain_name": domain_name,
                "domain_id": domain.get("id") if domain else None,
                "valid": bool(domain),
            }
            if not domain:
                binding["reason"] = "missing_domain_definition"
            bindings.append(binding)
    return sanitize_json_payload(bindings)


def _parse_filegdb_field_infos(root: ET.Element) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for node in root.iter():
        if _xml_local_name(node.tag) != "GPFieldInfoEx":
            continue
        name = _xml_first_direct_text(node, {"Name"})
        if not name:
            continue
        esri_type = _xml_first_direct_text(node, {"FieldType"})
        domain_name = _xml_first_direct_text(node, {"DomainName"})
        fields.append({
            "name": name,
            "type": _normalize_esri_field_type(esri_type),
            "esri_type": esri_type,
            "domain_name": domain_name,
        })
    return sanitize_json_payload(fields)


def _filegdb_subtype_summaries(
    items: list[dict[str, Any]],
    type_names_by_id: dict[str, str],
) -> list[dict[str, Any]]:
    """Parse ArcGIS Feature Class subtype definitions from GDB_Items.Definition XML."""
    summaries: list[dict[str, Any]] = []
    for item in items:
        summary = _catalog_item_summary(item, type_names_by_id)
        if not summary:
            continue
        definition = str(item.get("Definition") or item.get("definition") or "").strip()
        parsed = _parse_filegdb_subtype_definition(definition)
        if not parsed:
            continue
        summaries.append({
            "name": f"{summary.get('name')} subtypes",
            "source_layer_name": summary.get("name"),
            "source_physical_name": summary.get("physical_name"),
            "source_path": summary.get("path"),
            "source_group_path": summary.get("group_path"),
            "source_uuid": summary.get("uuid"),
            "field_name": parsed.get("field_name"),
            "default_code": parsed.get("default_code"),
            "subtypes": parsed.get("subtypes") or [],
            "type_name": "Subtype",
        })
    return sanitize_json_payload(summaries)


def _parse_filegdb_subtype_definition(definition: str) -> dict[str, Any] | None:
    text = str(definition or "").strip()
    if not text or "Subtype" not in text:
        return None
    try:
        root = ET.fromstring(text)
    except Exception:
        try:
            root = ET.fromstring(html.unescape(text))
        except Exception:
            return None

    field_name = _xml_first_text(root, {"SubtypeFieldName", "SubtypeField", "SubtypeFieldInfoName"})
    subtype_nodes = [
        node for node in root.iter()
        if _xml_local_name(node.tag) == "Subtype"
    ]
    subtypes: list[dict[str, Any]] = []
    for node in subtype_nodes:
        code = _xml_first_text(node, {"SubtypeCode", "Code"})
        name = _xml_first_text(node, {"SubtypeName", "Name"})
        if code in (None, "") and name in (None, ""):
            continue
        item: dict[str, Any] = {
            "code": _coerce_int_like(code),
            "name": name,
        }
        field_values = _parse_subtype_field_values(node)
        if field_values:
            item["field_values"] = field_values
        subtypes.append(item)

    if not field_name and not subtypes:
        return None
    return sanitize_json_payload({
        "field_name": field_name,
        "default_code": _coerce_int_like(_xml_first_text(root, {"DefaultSubtypeCode"})),
        "subtypes": subtypes,
    })


def _parse_subtype_field_values(node: ET.Element) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for candidate in node.iter():
        local = _xml_local_name(candidate.tag)
        if local not in {"SubtypeFieldInfo", "SubtypeFieldInfoEx", "FieldInfo", "SubtypeField"}:
            continue
        field_name = _xml_first_text(candidate, {"FieldName", "Name"})
        default_value = _xml_first_text(candidate, {"DefaultValue"})
        domain_name = _xml_first_text(candidate, {"DomainName"})
        if not any([field_name, default_value, domain_name]):
            continue
        values.append({
            key: value
            for key, value in {
                "field_name": field_name,
                "default_value": _coerce_int_like(default_value),
                "domain_name": domain_name,
            }.items()
            if value not in (None, "")
        })
    return sanitize_json_payload(values[:200])


def _enrich_subtype_domain_overrides(
    subtypes: list[dict[str, Any]],
    domains: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    domain_by_name = _domain_lookup_by_name(domains)
    enriched: list[dict[str, Any]] = []
    for summary in subtypes:
        if not isinstance(summary, dict):
            continue
        subtype_field_domains: list[dict[str, Any]] = []
        for subtype in summary.get("subtypes") or []:
            if not isinstance(subtype, dict):
                continue
            for field_value in subtype.get("field_values") or []:
                if not isinstance(field_value, dict) or not field_value.get("domain_name"):
                    continue
                domain_name = field_value.get("domain_name")
                domain = domain_by_name.get(str(domain_name).lower())
                item = {
                    "subtype_code": subtype.get("code"),
                    "subtype_name": subtype.get("name"),
                    "field_name": field_value.get("field_name"),
                    "domain_name": domain_name,
                    "domain_id": domain.get("id") if domain else None,
                    "valid": bool(domain),
                    "precedence": "subtype_domain",
                }
                if domain:
                    item["domain"] = _domain_for_field(domain, applied=True)
                else:
                    item["reason"] = "missing_domain_definition"
                subtype_field_domains.append(item)
        next_summary = dict(summary)
        if subtype_field_domains:
            next_summary["subtype_field_domains"] = subtype_field_domains
        enriched.append(next_summary)
    return sanitize_json_payload(enriched)


def _mark_domain_usage(
    domains: list[dict[str, Any]],
    field_bindings: list[dict[str, Any]],
    subtypes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    used_ids: set[str] = set()
    used_names: set[str] = set()
    for binding in field_bindings or []:
        if not isinstance(binding, dict) or not binding.get("valid"):
            continue
        if binding.get("domain_id"):
            used_ids.add(str(binding["domain_id"]).lower())
        if binding.get("domain_name"):
            used_names.add(str(binding["domain_name"]).lower())
    for subtype in subtypes or []:
        if not isinstance(subtype, dict):
            continue
        for override in subtype.get("subtype_field_domains") or []:
            if not isinstance(override, dict) or not override.get("valid"):
                continue
            if override.get("domain_id"):
                used_ids.add(str(override["domain_id"]).lower())
            if override.get("domain_name"):
                used_names.add(str(override["domain_name"]).lower())
    result = []
    for domain in domains or []:
        if not isinstance(domain, dict):
            continue
        is_used = (
            str(domain.get("id") or "").lower() in used_ids
            or str(domain.get("name") or "").lower() in used_names
        )
        next_domain = dict(domain)
        next_domain["usage"] = "used" if is_used else "unused"
        result.append(next_domain)
    return sanitize_json_payload(result)


def _domain_lookup_by_name(domains: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(domain.get("name") or "").lower(): domain
        for domain in domains or []
        if isinstance(domain, dict) and domain.get("name")
    }


def _domain_for_field(domain: dict[str, Any], *, applied: bool) -> dict[str, Any]:
    result = {
        key: domain.get(key)
        for key in ("id", "name", "type", "esri_type", "source", "values", "min", "max")
        if domain.get(key) is not None
    }
    result["applied"] = applied
    result["valid"] = True
    return sanitize_json_payload(result)


def _parse_xml_definition(definition: str) -> ET.Element | None:
    text = str(definition or "").strip()
    if not text:
        return None
    try:
        return ET.fromstring(text)
    except Exception:
        try:
            return ET.fromstring(html.unescape(text))
        except Exception:
            return None


def _xml_local_name(tag: Any) -> str:
    text = str(tag or "")
    if "}" in text:
        text = text.rsplit("}", 1)[-1]
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    return text


def _xml_first_text(root: ET.Element, names: set[str]) -> str | None:
    for node in root.iter():
        if _xml_local_name(node.tag) in names:
            value = "".join(node.itertext()).strip()
            return html.unescape(value) if value else None
    return None


def _xml_first_direct_text(root: ET.Element, names: set[str]) -> str | None:
    for node in list(root):
        if _xml_local_name(node.tag) in names:
            value = "".join(node.itertext()).strip()
            return html.unescape(value) if value else None
    return None


def _coerce_int_like(value: Any) -> Any:
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        number = int(text)
    except Exception:
        return text
    return number


def _coerce_scalar_value(value: Any) -> Any:
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        number = int(text)
    except Exception:
        try:
            number = float(text)
        except Exception:
            return text
    return number


def _fallback_domain_id(name: Any) -> str:
    text = sanitize_filename(str(name or "domain")).strip("_").lower() or "domain"
    return f"name:{text}"


def _normalize_filegdb_domain_type(type_name: str) -> str:
    text = str(type_name or "").lower()
    if "coded" in text:
        return "coded_value"
    if "range" in text:
        return "range"
    return "domain"


def _normalize_esri_field_type(esri_type: Any) -> str | None:
    text = str(esri_type or "").lower()
    if not text:
        return None
    if any(token in text for token in ("smallinteger", "integer", "oid")):
        return "integer"
    if any(token in text for token in ("double", "single", "float")):
        return "decimal"
    if any(token in text for token in ("string", "guid", "globalid", "xml")):
        return "string"
    if "date" in text:
        return "date"
    if "blob" in text or "raster" in text:
        return "binary"
    if "geometry" in text:
        return "geometry"
    return text.replace("esrifieldtype", "") or text


def _relationship_summaries(
    relationships: list[dict[str, Any]],
    item_summaries: list[dict[str, Any]],
    type_names_by_id: dict[str, str],
) -> list[dict[str, Any]]:
    item_by_id = {
        str(item.get("uuid")): item for item in item_summaries if item.get("uuid")
    }
    result = []
    for row in relationships:
        origin_id = str(row.get("OriginID") or row.get("originid") or "").strip()
        destination_id = str(row.get("DestID") or row.get("DestinationID") or row.get("destid") or "").strip()
        type_id = str(row.get("Type") or row.get("type") or "").strip()
        result.append({
            "uuid": str(row.get("UUID") or row.get("uuid") or "").strip() or None,
            "origin_id": origin_id or None,
            "origin_name": (item_by_id.get(origin_id) or {}).get("name"),
            "destination_id": destination_id or None,
            "destination_name": (item_by_id.get(destination_id) or {}).get("name"),
            "type_id": type_id or None,
            "type_name": type_names_by_id.get(type_id),
        })
    return sanitize_json_payload(result)


def _attachment_summaries(
    items: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    attachment_tables = [
        item for item in items
        if "attach" in str(item.get("name") or "").lower()
        or "attach" in str(item.get("type_name") or "").lower()
    ]
    relationship_matches = [
        rel for rel in relationships
        if "attach" in str(rel.get("type_name") or "").lower()
        or "attach" in str(rel.get("origin_name") or "").lower()
        or "attach" in str(rel.get("destination_name") or "").lower()
    ]
    summaries = []
    for item in attachment_tables:
        summaries.append({
            "attachment_table_name": item.get("name"),
            "group_path": item.get("group_path"),
            "type_name": item.get("type_name"),
        })
    for rel in relationship_matches:
        summaries.append({
            "relationship_name": rel.get("type_name"),
            "origin_name": rel.get("origin_name"),
            "destination_name": rel.get("destination_name"),
        })
    return sanitize_json_payload(summaries)


def _select_record_fields(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    result = {}
    lower_lookup = {str(key).lower(): key for key in row.keys()}
    for field in fields:
        key = lower_lookup.get(field.lower())
        if key is not None and row.get(key) not in (None, ""):
            result[field] = row.get(key)
    return result


def _apply_filegdb_catalog_metadata(
    layers: list[dict[str, Any]],
    filegdb_metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    catalog_items = filegdb_metadata.get("items") if isinstance(filegdb_metadata, dict) else []
    if not isinstance(catalog_items, list):
        return layers

    relationships = filegdb_metadata.get("relationships") or []
    domains = filegdb_metadata.get("domains") or []
    field_domain_bindings = filegdb_metadata.get("field_domain_bindings") or []
    subtypes = filegdb_metadata.get("subtypes") or []
    attachments = filegdb_metadata.get("attachments") or []
    lookup: dict[str, dict[str, Any]] = {}
    for item in catalog_items:
        if not isinstance(item, dict):
            continue
        for key in (item.get("name"), item.get("physical_name")):
            if key:
                lookup[str(key).lower()] = item

    result = []
    for layer in layers:
        name = str(layer.get("source_layer_name") or layer.get("name") or "")
        catalog_item = lookup.get(name.lower())
        if catalog_item:
            layer = dict(layer)
            group_path = catalog_item.get("group_path")
            if group_path and not layer.get("source_group_path"):
                layer["source_group_path"] = group_path
            layer["filegdb_catalog_item"] = {
                key: catalog_item.get(key)
                for key in ("uuid", "name", "physical_name", "path", "type_name")
                if catalog_item.get(key) is not None
            }
            layer["filegdb_relationships"] = _relationships_for_catalog_item(catalog_item, relationships)
            field_bindings = _field_domain_bindings_for_catalog_item(catalog_item, field_domain_bindings)
            subtype_matches = _domain_or_subtype_matches(catalog_item, subtypes)
            subtype_field_domains = _subtype_field_domains_for_subtypes(subtype_matches)
            layer["filegdb_field_domains"] = field_bindings
            layer["filegdb_domains"] = _domains_for_field_bindings(field_bindings, domains, subtype_field_domains)
            layer["subtype_field_domains"] = subtype_field_domains
            layer["domain_validation"] = _domain_validation_summary(field_bindings, subtype_field_domains)
            layer["fields"] = _enrich_schema_fields_with_domains(layer.get("schema") or [], field_bindings, domains)
            layer["filegdb_subtypes"] = _domain_or_subtype_matches(catalog_item, subtypes)
            attachment_summary = _attachments_for_catalog_item(catalog_item, attachments, relationships)
            if attachment_summary:
                layer.update(attachment_summary)
            if _is_filegdb_attachment_item(catalog_item, name):
                layer.update({
                    "is_spatial": False,
                    "gdb_item_type": "attachment_table",
                    "processing_capability": "metadata_only",
                    "processing_status": "metadata_only",
                    "processing_error_code": "filegdb_attachment_metadata",
                })
            elif _is_filegdb_multipatch_item(catalog_item, layer):
                layer.update({
                    "is_spatial": False,
                    "gdb_item_type": "multipatch",
                    "processing_capability": "metadata_only",
                    "processing_status": "metadata_only",
                    "processing_error_code": "unsupported_gdb_multipatch",
                    "processing_error": "Multipatch is a 3D FileGDB geometry. It is cataloged as read-only metadata because the current map renderer does not support 3D multipatch surfaces.",
                    "map_disabled_reason": "unsupported_gdb_multipatch",
                    "source_kind": "advanced_gdb_object",
                })
        result.append(layer)
    return sanitize_json_payload(result)


def _catalog_metadata_only_layers(
    discovered_layers: list[dict[str, Any]],
    filegdb_metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    """Surface non-convertible catalog objects without exposing raw system tables."""
    catalog_items = filegdb_metadata.get("items") if isinstance(filegdb_metadata, dict) else []
    if not isinstance(catalog_items, list):
        return []

    discovered_names: set[str] = set()
    for layer in discovered_layers:
        for key in (layer.get("name"), layer.get("source_layer_name")):
            if key:
                discovered_names.add(str(key).lower())

    result: list[dict[str, Any]] = []
    for item in catalog_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("physical_name") or "").strip()
        if not name or name.lower() in discovered_names or _is_filegdb_system_layer(name):
            continue
        type_text = str(item.get("type_name") or name or "").lower()
        if _is_catalog_group_or_section(type_text):
            continue

        error_code = _catalog_metadata_error_code(type_text)
        if not error_code:
            continue
        result.append({
            "name": name,
            "source_display_name": name,
            "source_layer_name": name,
            "source_group_path": item.get("group_path"),
            "gdb_item_type": _catalog_item_type_slug(type_text),
            "processing_capability": "metadata_only",
            "processing_status": "metadata_only",
            "processing_error_code": error_code,
            "filegdb_catalog_item": {
                key: item.get(key)
                for key in ("uuid", "name", "physical_name", "path", "type_name")
                if item.get(key) is not None
            },
            "is_spatial": False,
        })
    return sanitize_json_payload(result)


def _filter_catalog_metadata_replaced_by_rasters(
    metadata_layers: list[dict[str, Any]],
    raster_sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop unsupported raster catalog placeholders once GDAL exposes the raster."""
    raster_names = {
        str(value).strip().lower()
        for source in raster_sources or []
        for value in (
            source.get("name"),
            source.get("source_display_name"),
            source.get("source_layer_name"),
        )
        if str(value or "").strip()
    }
    if not raster_names:
        return metadata_layers

    result = []
    for layer in metadata_layers or []:
        layer_name = str(
            layer.get("name")
            or layer.get("source_display_name")
            or layer.get("source_layer_name")
            or ""
        ).strip().lower()
        if (
            layer.get("processing_error_code") == "unsupported_gdb_raster"
            and layer_name in raster_names
        ):
            continue
        result.append(layer)
    return sanitize_json_payload(result)


def _is_catalog_group_or_section(type_text: str) -> bool:
    return any(
        token in type_text
        for token in (
            "feature dataset",
            "domain",
            "subtype",
            "spatial reference",
            "workspace",
            "folder",
        )
    )


def _catalog_metadata_error_code(type_text: str) -> str | None:
    type_text = str(type_text or "").lower()
    if any(token in type_text for token in ("raster", "mosaic")):
        return "unsupported_gdb_raster"
    if any(token in type_text for token in ("attachment", "__attach")):
        return "filegdb_attachment_metadata"
    if "relationship" in type_text:
        return "gdb_relationship_metadata"
    if any(
        token in type_text
        for token in (
            "annotation",
            "dimension",
            "topology",
            "network",
            "geometric network",
            "terrain",
            "parcel",
            "utility",
            "trace",
            "catalog",
            "oriented",
            "trajectory",
            "representation",
            "schematic",
            "route",
            "linear referencing",
            "locator",
            "replica",
            "survey",
            "3d",
        )
    ):
        return "unsupported_gdb_object"
    if any(token in type_text for token in ("feature class", "table")):
        return "gdb_catalog_item_unreadable"
    return None


def _catalog_item_type_slug(type_text: str) -> str:
    type_text = str(type_text or "").lower()
    if "raster" in type_text or "mosaic" in type_text:
        return "unsupported_raster_dataset"
    if "attachment" in type_text or "__attach" in type_text:
        return "attachment_table"
    if "relationship" in type_text:
        return "relationship_class"
    if "annotation" in type_text:
        return "annotation"
    if "dimension" in type_text:
        return "dimension"
    if "topology" in type_text:
        return "topology"
    if "network" in type_text:
        return "network_dataset"
    if "parcel" in type_text:
        return "parcel_fabric"
    if "utility" in type_text:
        return "utility_network"
    if "trace" in type_text:
        return "trace_network"
    if "terrain" in type_text:
        return "terrain"
    if "table" in type_text:
        return "table"
    if "feature class" in type_text:
        return "feature_class"
    return "unsupported_gdb_object"


def _is_filegdb_attachment_item(catalog_item: dict[str, Any], layer_name: str | None = None) -> bool:
    text = " ".join(
        str(value or "").lower()
        for value in (
            layer_name,
            catalog_item.get("name"),
            catalog_item.get("physical_name"),
            catalog_item.get("type_name"),
            catalog_item.get("path"),
        )
    )
    return "attachment" in text or "__attach" in text


def _is_filegdb_multipatch_item(catalog_item: dict[str, Any], layer: dict[str, Any]) -> bool:
    text = " ".join(
        str(value or "").lower()
        for value in (
            catalog_item.get("name"),
            catalog_item.get("physical_name"),
            catalog_item.get("path"),
            layer.get("name"),
            layer.get("source_layer_name"),
            layer.get("raw_geometry_type"),
            layer.get("processing_error"),
        )
    )
    return "multipatch" in text or "multi patch" in text or "geometry type is not supported: 2147483648" in text


def _catalog_item_match_tokens(item: dict[str, Any]) -> set[str]:
    return {
        str(value).lower()
        for value in (
            item.get("name"),
            item.get("physical_name"),
            item.get("path"),
            item.get("uuid"),
        )
        if value
    }


def _relationships_for_catalog_item(
    catalog_item: dict[str, Any],
    relationships: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    tokens = _catalog_item_match_tokens(catalog_item)
    matches = []
    for rel in relationships if isinstance(relationships, list) else []:
        if not isinstance(rel, dict):
            continue
        rel_tokens = {
            str(value).lower()
            for value in (
                rel.get("origin_id"),
                rel.get("origin_name"),
                rel.get("destination_id"),
                rel.get("destination_name"),
            )
            if value
        }
        if tokens & rel_tokens:
            matches.append(rel)
    return sanitize_json_payload(matches[:50])


def _domain_or_subtype_matches(
    catalog_item: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(candidates, list):
        return []
    definition = str(catalog_item.get("definition") or "").lower()
    group_path = str(catalog_item.get("group_path") or "").lower()
    catalog_uuid = str(catalog_item.get("uuid") or "").lower()
    catalog_names = {
        str(value).strip().lower()
        for value in (
            catalog_item.get("name"),
            catalog_item.get("physical_name"),
            catalog_item.get("path"),
        )
        if str(value or "").strip()
    }
    matches = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_name = str(candidate.get("name") or "").lower()
        candidate_group = str(candidate.get("group_path") or "").lower()
        candidate_source_uuid = str(candidate.get("source_uuid") or "").lower()
        candidate_source_names = {
            str(value).strip().lower()
            for value in (
                candidate.get("source_layer_name"),
                candidate.get("source_physical_name"),
                candidate.get("source_path"),
            )
            if str(value or "").strip()
        }
        if (
            catalog_uuid and candidate_source_uuid and catalog_uuid == candidate_source_uuid
        ) or (
            bool(catalog_names & candidate_source_names)
        ) or (
            candidate_name and candidate_name in definition
        ) or (
            group_path and candidate_group and candidate_group == group_path
        ):
            matches.append({
                key: candidate.get(key)
                for key in (
                    "name", "path", "group_path", "type_name",
                    "source_layer_name", "source_path", "field_name",
                    "default_code", "subtypes", "subtype_field_domains",
                )
                if candidate.get(key) is not None
            })
    return sanitize_json_payload(matches[:50])


def _field_domain_bindings_for_catalog_item(
    catalog_item: dict[str, Any],
    bindings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(bindings, list):
        return []
    tokens = _catalog_item_match_tokens(catalog_item)
    catalog_uuid = str(catalog_item.get("uuid") or "").lower()
    matches: list[dict[str, Any]] = []
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        binding_uuid = str(binding.get("source_uuid") or "").lower()
        binding_tokens = {
            str(value).lower()
            for value in (
                binding.get("source_layer_name"),
                binding.get("source_physical_name"),
                binding.get("source_path"),
            )
            if value
        }
        if (catalog_uuid and binding_uuid == catalog_uuid) or (tokens & binding_tokens):
            matches.append({
                key: binding.get(key)
                for key in (
                    "field_name", "domain_id", "domain_name", "valid", "reason",
                    "source_layer_name", "source_path",
                )
                if binding.get(key) is not None
            })
    return sanitize_json_payload(matches[:500])


def _domains_for_field_bindings(
    bindings: list[dict[str, Any]],
    domains: list[dict[str, Any]],
    subtype_field_domains: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    domain_by_name = _domain_lookup_by_name(domains)
    domain_by_id = {
        str(domain.get("id") or "").lower(): domain
        for domain in domains or []
        if isinstance(domain, dict) and domain.get("id")
    }
    selected: dict[str, dict[str, Any]] = {}
    for binding in bindings or []:
        if not isinstance(binding, dict) or not binding.get("valid"):
            continue
        domain = domain_by_id.get(str(binding.get("domain_id") or "").lower()) or domain_by_name.get(
            str(binding.get("domain_name") or "").lower()
        )
        if domain:
            selected[str(domain.get("id") or domain.get("name"))] = domain
    for override in subtype_field_domains or []:
        if not isinstance(override, dict) or not override.get("valid"):
            continue
        domain = override.get("domain")
        if isinstance(domain, dict):
            selected[str(domain.get("id") or domain.get("name"))] = domain
    return sanitize_json_payload(list(selected.values()))


def _subtype_field_domains_for_subtypes(subtypes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for subtype_summary in subtypes or []:
        if not isinstance(subtype_summary, dict):
            continue
        for override in subtype_summary.get("subtype_field_domains") or []:
            if isinstance(override, dict):
                result.append(override)
    return sanitize_json_payload(result[:500])


def _domain_validation_summary(
    bindings: list[dict[str, Any]],
    subtype_field_domains: list[dict[str, Any]],
) -> dict[str, Any]:
    valid = sum(1 for item in bindings or [] if isinstance(item, dict) and item.get("valid"))
    missing = sum(1 for item in bindings or [] if isinstance(item, dict) and item.get("valid") is False)
    overrides = len([item for item in subtype_field_domains or [] if isinstance(item, dict)])
    invalid_overrides = sum(
        1 for item in subtype_field_domains or [] if isinstance(item, dict) and item.get("valid") is False
    )
    return sanitize_json_payload({
        "valid_bindings": valid,
        "missing_bindings": missing,
        "applied_bindings": valid,
        "subtype_overrides": overrides,
        "invalid_subtype_overrides": invalid_overrides,
        "precedence": "subtype_domain > field_domain > no_domain",
    })


def _enrich_schema_fields_with_domains(
    schema: list[dict[str, Any]],
    bindings: list[dict[str, Any]],
    domains: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    domain_by_name = _domain_lookup_by_name(domains)
    domain_by_id = {
        str(domain.get("id") or "").lower(): domain
        for domain in domains or []
        if isinstance(domain, dict) and domain.get("id")
    }
    binding_by_field = {
        str(binding.get("field_name") or "").lower(): binding
        for binding in bindings or []
        if isinstance(binding, dict) and binding.get("field_name")
    }
    fields: list[dict[str, Any]] = []
    for raw_field in schema or []:
        if not isinstance(raw_field, dict):
            continue
        name = raw_field.get("name")
        field = {
            "name": name,
            "type": _normalize_schema_field_type(raw_field.get("type")),
            "storage_type": raw_field.get("type"),
        }
        binding = binding_by_field.get(str(name or "").lower())
        if binding:
            domain = domain_by_id.get(str(binding.get("domain_id") or "").lower()) or domain_by_name.get(
                str(binding.get("domain_name") or "").lower()
            )
            if domain and binding.get("valid"):
                field["esri_type"] = domain.get("esri_type")
                field["domain"] = _domain_for_field(domain, applied=True)
            else:
                field["domain"] = {
                    "name": binding.get("domain_name"),
                    "applied": False,
                    "valid": False,
                    "reason": binding.get("reason") or "missing_domain_definition",
                }
        fields.append(field)
    return sanitize_json_payload(fields)


def _normalize_schema_field_type(value: Any) -> str | None:
    text = str(value or "").lower()
    if not text:
        return None
    if any(token in text for token in ("int", "uint")):
        return "integer"
    if any(token in text for token in ("real", "double", "float", "decimal")):
        return "decimal"
    if any(token in text for token in ("date", "time")):
        return "date"
    if any(token in text for token in ("binary", "blob", "geometry")):
        return "binary"
    if any(token in text for token in ("str", "object", "char", "text")):
        return "string"
    return text


def _attachments_for_catalog_item(
    catalog_item: dict[str, Any],
    attachments: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> dict[str, Any]:
    tokens = _catalog_item_match_tokens(catalog_item)
    matched_tables = []
    if isinstance(attachments, list):
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            attachment_tokens = {
                str(value).lower()
                for value in (
                    attachment.get("attachment_table_name"),
                    attachment.get("origin_name"),
                    attachment.get("destination_name"),
                )
                if value
            }
            if tokens & attachment_tokens:
                matched_tables.append(attachment.get("attachment_table_name") or attachment.get("destination_name"))

    matched_relationships = _relationships_for_catalog_item(catalog_item, relationships)
    catalog_uuid = str(catalog_item.get("uuid") or "").lower()
    catalog_name = str(catalog_item.get("name") or catalog_item.get("physical_name") or "").lower()
    has_attachment_relationship = any(
        "attach" in str(rel.get("type_name") or rel.get("origin_name") or rel.get("destination_name") or "").lower()
        for rel in matched_relationships
        if isinstance(rel, dict)
    )
    if not matched_tables and not has_attachment_relationship:
        return {}
    relationship_table_name = None
    for rel in matched_relationships:
        if not isinstance(rel, dict):
            continue
        origin_id = str(rel.get("origin_id") or "").lower()
        origin_name = str(rel.get("origin_name") or "").lower()
        destination_id = str(rel.get("destination_id") or "").lower()
        destination_name = str(rel.get("destination_name") or "").lower()
        destination_name_raw = rel.get("destination_name")
        origin_name_raw = rel.get("origin_name")
        if (catalog_uuid and origin_id == catalog_uuid) or (catalog_name and origin_name == catalog_name):
            relationship_table_name = destination_name_raw
            break
        if (catalog_uuid and destination_id == catalog_uuid) or (catalog_name and destination_name == catalog_name):
            relationship_table_name = origin_name_raw
            break
    return sanitize_json_payload({
        "has_attachments": True,
        "attachment_table_name": next((name for name in matched_tables if name), None) or relationship_table_name,
        "attachment_count": None,
    })


def _summarize_filegdb_raster_support(
    manifest: list[dict[str, Any]],
    raster_sources: list[dict[str, Any]],
    catalog_metadata_layers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Summarize FileGDB raster/mosaic support without exposing internal raster tables as data."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(row: dict[str, Any]) -> None:
        key = str(row.get("subdataset_name") or row.get("source_subdataset_name") or row.get("name") or "").lower()
        if not key or key in seen:
            return
        seen.add(key)
        rows.append(row)

    for item in manifest or []:
        if not isinstance(item, dict):
            continue
        gdb_type = str(item.get("gdb_item_type") or "").lower()
        error_code = str(item.get("processing_error_code") or "").lower()
        is_raster_item = (
            item.get("source_kind") == "raster"
            or "raster" in gdb_type
            or "mosaic" in gdb_type
            or error_code in {"unsupported_gdb_raster", "filegdb_internal_raster_table"}
        )
        if not is_raster_item:
            continue
        add({
            "name": item.get("source_display_name") or item.get("source_name") or item.get("name"),
            "subdataset_name": item.get("source_subdataset_name") or item.get("subdataset_name"),
            "gdb_item_type": item.get("gdb_item_type"),
            "processing_status": item.get("processing_status"),
            "processing_capability": item.get("processing_capability"),
            "processing_error_code": item.get("processing_error_code"),
            "driver": item.get("driver"),
            "band_count": item.get("band_count"),
            "width": item.get("width"),
            "height": item.get("height"),
            "dtype": item.get("dtype"),
            "crs": item.get("crs"),
            "can_map": item.get("processing_capability") == "map" and item.get("processing_status") == "ready",
            "readable_by_runtime": item.get("processing_error_code") not in {
                "unsupported_gdb_raster",
                "filegdb_internal_raster_table",
            },
        })

    for source in raster_sources or []:
        add({
            "name": source.get("name"),
            "subdataset_name": source.get("subdataset_name"),
            "gdb_item_type": source.get("gdb_item_type"),
            "processing_status": source.get("processing_status"),
            "driver": source.get("driver"),
            "band_count": source.get("band_count"),
            "width": source.get("width"),
            "height": source.get("height"),
            "dtype": source.get("dtype"),
            "crs": source.get("crs"),
            "can_map": False,
            "readable_by_runtime": True,
        })

    for layer in catalog_metadata_layers or []:
        if layer.get("processing_error_code") != "unsupported_gdb_raster":
            continue
        add({
            "name": layer.get("source_display_name") or layer.get("name"),
            "subdataset_name": layer.get("source_subdataset_name"),
            "gdb_item_type": layer.get("gdb_item_type"),
            "processing_status": layer.get("processing_status"),
            "processing_capability": layer.get("processing_capability"),
            "processing_error_code": layer.get("processing_error_code"),
            "can_map": False,
            "readable_by_runtime": False,
        })

    return sanitize_json_payload(rows)


def _filegdb_runtime_capabilities() -> dict[str, Any]:
    vector_driver = ogr.GetDriverByName(FILEGDB_DRIVER)
    raster_driver = gdal.GetDriverByName(FILEGDB_DRIVER)
    create_datasource_cap = getattr(ogr, "ODrCCreateDataSource", "CreateDataSource")
    delete_datasource_cap = getattr(ogr, "ODrCDeleteDataSource", "DeleteDataSource")
    vector_write = bool(
        vector_driver
        and (
            vector_driver.TestCapability(create_datasource_cap)
            or vector_driver.TestCapability(delete_datasource_cap)
        )
    )
    raster_read = bool(raster_driver)
    raster_write = bool(
        raster_driver
        and str(raster_driver.GetMetadataItem(gdal.DCAP_CREATE) or "").upper() == "YES"
    )
    return sanitize_json_payload({
        "driver": FILEGDB_DRIVER,
        "vector_read": bool(vector_driver),
        "vector_write": vector_write,
        "raster_read": raster_read,
        "raster_write": raster_write,
    })


def _filegdb_rebuild_support_metadata() -> dict[str, Any]:
    capabilities = _filegdb_runtime_capabilities()
    supported_child_kinds = ["vector", "tabular"] if capabilities.get("vector_write") else []
    unsupported_child_kinds = ["raster", "metadata_only", "advanced_gdb_object"]
    return sanitize_json_payload({
        "supported": bool(supported_child_kinds),
        "mode": "rebuilt_from_ready_children" if supported_child_kinds else "not_supported_by_runtime",
        "supported_child_kinds": supported_child_kinds,
        "unsupported_child_kinds": unsupported_child_kinds,
        "preserves_original_system_tables": True,
        "preserves_raster_datasets": True,
        "preserves_advanced_objects": True,
        "applies_vector_child_updates": bool(supported_child_kinds),
        "applies_table_child_updates": bool(supported_child_kinds),
        "applies_raster_child_updates": False,
        "applies_advanced_object_updates": False,
        "runtime": capabilities,
    })


def _discover_filegdb_layers(container_path: Path) -> list[dict[str, Any]]:
    user_layers = _discover_ogr_layers_with_gdal(
        container_path,
        driver_name=FILEGDB_DRIVER,
        open_options=[],
    )
    all_layers = _discover_ogr_layers_with_gdal(
        container_path,
        driver_name=FILEGDB_DRIVER,
        open_options=[FILEGDB_LIST_ALL_TABLES_OPTION],
    )
    if not user_layers and not all_layers:
        return []

    discovered: list[dict[str, Any]] = []
    user_names = {str(layer.get("name")) for layer in user_layers}
    for layer in user_layers:
        name = str(layer.get("name") or "")
        if _is_filegdb_raster_internal_table(name):
            discovered.append(_as_filegdb_raster_internal_metadata_layer(layer))
        elif _is_filegdb_system_layer(name):
            discovered.append(_as_filegdb_metadata_layer(layer))
        else:
            layer["_source_driver"] = FILEGDB_DRIVER
            layer["source_layer_name"] = name
            discovered.append(layer)

    for layer in all_layers:
        name = str(layer.get("name") or "")
        if name in user_names:
            continue
        if _is_filegdb_raster_internal_table(name):
            discovered.append(_as_filegdb_raster_internal_metadata_layer(layer))
        else:
            discovered.append(_as_filegdb_metadata_layer(layer))

    return sanitize_json_payload(discovered)


def _discover_ignored_filegdb_package_files(gdb_path: Path) -> list[dict[str, Any]]:
    """List loose geospatial files inside a .gdb folder without treating them as GDB content."""
    ignored: list[dict[str, Any]] = []
    for file_path in sorted(path for path in gdb_path.rglob("*") if path.is_file()):
        filename = file_path.name.lower()
        suffix = file_path.suffix.lower()
        if (
            suffix not in LOOSE_FILEGDB_PACKAGE_EXTENSIONS
            and not filename.endswith(LOOSE_FILEGDB_PACKAGE_SUFFIXES)
        ):
            continue
        relative_path = _relative_source_path(gdb_path, file_path)
        ignored.append({
            "path": str(relative_path).replace("\\", "/"),
            "filename": file_path.name,
            "extension": suffix,
            "reason": "not_registered_filegdb_content",
        })
    return sanitize_json_payload(ignored)


def _relative_source_path(root: Path, file_path: Path) -> Path:
    try:
        return file_path.relative_to(root)
    except ValueError:
        return Path(file_path.name)


def _discover_ogr_layers(container_path: Path) -> list[dict[str, Any]]:
    try:
        raw_layers = pyogrio.list_layers(str(container_path))
    except Exception as exc:
        logger.warning("container_vector_discovery_failed", path=str(container_path), error=str(exc))
        return []

    layers: list[dict[str, Any]] = []
    for row in raw_layers:
        if isinstance(row, str):
            name = row
            raw_geometry_type = None
        else:
            values = row.tolist() if hasattr(row, "tolist") else list(row)
            name = str(values[0])
            raw_geometry_type = values[1] if len(values) > 1 else None

        item: dict[str, Any] = {
            "name": name,
            "gdb_item_type": "feature_class" if _is_spatial_geometry_type(raw_geometry_type) else "table",
            "raw_geometry_type": str(raw_geometry_type) if raw_geometry_type is not None else None,
            "processing_status": "discovered",
        }
        try:
            info = read_vector_layer_info(container_path, name)
            geometry_types = _normalize_geometry_types(info.get("geometry_types"))
            geometry_metadata = _geometry_family_metadata(geometry_types)
            item.update({
                "driver": info.get("driver"),
                "geometry_types": geometry_types,
                **geometry_metadata,
                "crs": info.get("crs"),
                "feature_count": info.get("feature_count"),
                "bounds": info.get("bounds"),
                "bounds_wgs84": info.get("bounds_wgs84"),
                "schema": info.get("schema"),
                "is_spatial": bool(geometry_types),
                "gdb_item_type": "feature_class" if geometry_types else "table",
            })
        except Exception as exc:
            item.update({
                "is_spatial": _is_spatial_geometry_type(raw_geometry_type),
                "processing_status": "metadata_only",
                "processing_error_code": "layer_info_unreadable",
                "processing_error": str(exc),
            })
        layers.append(sanitize_json_payload(item))
    return layers


def _discover_ogr_layers_with_gdal(
    container_path: Path,
    *,
    driver_name: str,
    open_options: list[str],
) -> list[dict[str, Any]]:
    try:
        dataset = gdal.OpenEx(
            str(container_path),
            gdal.OF_VECTOR,
            allowed_drivers=[driver_name],
            open_options=open_options,
        )
    except Exception as exc:
        logger.warning(
            "container_vector_gdal_discovery_failed",
            path=str(container_path),
            driver=driver_name,
            open_options=open_options,
            error=str(exc),
        )
        return []
    if dataset is None:
        return []

    try:
        layers: list[dict[str, Any]] = []
        for index in range(dataset.GetLayerCount()):
            layer = dataset.GetLayer(index)
            if layer is None:
                continue
            layers.append(_read_gdal_layer_info(dataset, layer))
        return sanitize_json_payload(layers)
    finally:
        dataset = None


def _read_gdal_layer_info(dataset: gdal.Dataset, layer: ogr.Layer) -> dict[str, Any]:
    definition = layer.GetLayerDefn()
    layer_name = layer.GetName()
    geometry_name = _ogr_geometry_type_name(definition.GetGeomType())
    geometry_types = _normalize_geometry_types(geometry_name)
    geometry_metadata = _geometry_family_metadata(geometry_types)

    raw_crs = None
    normalized_crs = None
    try:
        spatial_ref = layer.GetSpatialRef()
        if spatial_ref is not None:
            raw_crs = spatial_ref.ExportToWkt()
            normalized_crs = normalize_crs(raw_crs) or raw_crs
    except Exception:
        raw_crs = None
        normalized_crs = None

    bounds = None
    if geometry_types:
        try:
            extent = layer.GetExtent()
            if extent is not None:
                min_x, max_x, min_y, max_y = extent
                bounds = [min_x, min_y, max_x, max_y]
        except Exception:
            bounds = None

    feature_count = None
    try:
        count = layer.GetFeatureCount()
        if count >= 0:
            feature_count = count
    except Exception:
        feature_count = None

    fields = []
    field_names = []
    for field_index in range(definition.GetFieldCount()):
        field_defn = definition.GetFieldDefn(field_index)
        field_name = field_defn.GetName()
        field_names.append(field_name)
        fields.append({
            "name": field_name,
            "type": field_defn.GetFieldTypeName(field_defn.GetType()),
        })

    return {
        "name": layer_name,
        "driver": dataset.GetDriver().ShortName if dataset.GetDriver() else None,
        "gdb_item_type": "feature_class" if geometry_types else "table",
        "raw_geometry_type": geometry_name,
        "geometry_types": geometry_types,
        **geometry_metadata,
        "crs": normalized_crs,
        "raw_crs": raw_crs,
        "feature_count": feature_count,
        "bounds": bounds,
        "bounds_wgs84": reproject_bounds_to_wgs84(bounds, normalized_crs)
        if bounds is not None and normalized_crs is not None
        else None,
        "schema": normalize_schema_types(fields),
        "field_names": field_names,
        "is_spatial": bool(geometry_types),
        "processing_status": "discovered",
    }


def _ogr_geometry_type_name(raw_type: int | None) -> str | None:
    if raw_type is None:
        return None
    flat_type = ogr.GT_Flatten(raw_type)
    if flat_type in {ogr.wkbNone, ogr.wkbUnknown}:
        return None
    name = ogr.GeometryTypeToName(raw_type)
    if not name or name.lower() in {"none", "unknown"}:
        return None
    return name


def _is_filegdb_system_layer(name: str) -> bool:
    return str(name or "").upper().startswith("GDB_")


def _is_filegdb_raster_internal_table(name: str) -> bool:
    lower_name = str(name or "").strip().lower()
    return lower_name.startswith(FILEGDB_RASTER_INTERNAL_TABLE_PREFIXES)


def _as_filegdb_raster_internal_metadata_layer(layer: dict[str, Any]) -> dict[str, Any]:
    item = dict(layer)
    item.update({
        "is_spatial": False,
        "gdb_item_type": "raster_internal_table",
        "processing_capability": "metadata_only",
        "processing_status": "metadata_only",
        "processing_error_code": "filegdb_internal_raster_table",
        "processing_error": "Internal FileGDB raster storage table. Raster is surfaced separately when GDAL can read it.",
    })
    return sanitize_json_payload(item)


def _as_filegdb_metadata_layer(layer: dict[str, Any]) -> dict[str, Any]:
    item = dict(layer)
    item.update({
        "is_spatial": False,
        "gdb_item_type": "system_table" if _is_filegdb_system_layer(str(layer.get("name") or "")) else "metadata_table",
        "processing_capability": "metadata_only",
        "processing_status": "metadata_only",
        "processing_error_code": "filegdb_internal_metadata",
    })
    return sanitize_json_payload(item)


def _discover_raster_sources(container_path: Path) -> list[dict[str, Any]]:
    try:
        dataset = gdal.OpenEx(str(container_path), gdal.OF_RASTER)
    except Exception as exc:
        logger.debug("container_raster_open_failed", path=str(container_path), error=str(exc))
        return []
    if dataset is None:
        return []

    try:
        subdatasets = dataset.GetSubDatasets() or []
        sources = []
        for index, (name, description) in enumerate(subdatasets, start=1):
            simple_name = _subdataset_display_name(name, fallback=f"raster_{index}")
            sources.append({
                "name": simple_name,
                "description": description,
                "subdataset_name": name,
                "gdb_item_type": "raster_dataset",
                "processing_status": "discovered",
            })
        if not sources and dataset.RasterCount > 0:
            metadata = dataset.GetMetadata() or {}
            raster_name = (
                metadata.get("RASTER_DATASET")
                or metadata.get("NAME")
                or container_path.stem
                or "raster"
            )
            driver = dataset.GetDriver()
            sources.append({
                "name": str(raster_name),
                "description": dataset.GetDescription() or container_path.name,
                "subdataset_name": None,
                "gdb_item_type": "raster_dataset",
                "processing_status": "discovered",
                "band_count": dataset.RasterCount,
                "width": dataset.RasterXSize,
                "height": dataset.RasterYSize,
                "driver": driver.ShortName if driver else None,
                **_read_gdal_raster_info(dataset),
            })
        return sanitize_json_payload(sources)
    finally:
        dataset = None


def _read_gdal_raster_info(dataset: gdal.Dataset) -> dict[str, Any]:
    raw_crs = None
    normalized_crs = None
    try:
        raw_crs = dataset.GetProjectionRef() or dataset.GetProjection() or None
        if raw_crs:
            normalized_crs = normalize_crs(raw_crs) or raw_crs
    except Exception:
        raw_crs = None
        normalized_crs = None

    geo_transform = None
    bounds = None
    try:
        geo_transform_values = dataset.GetGeoTransform()
        if geo_transform_values:
            geo_transform = list(geo_transform_values)
            width = int(dataset.RasterXSize or 0)
            height = int(dataset.RasterYSize or 0)
            if width > 0 and height > 0:
                corners = [
                    _apply_geo_transform(geo_transform_values, 0, 0),
                    _apply_geo_transform(geo_transform_values, width, 0),
                    _apply_geo_transform(geo_transform_values, width, height),
                    _apply_geo_transform(geo_transform_values, 0, height),
                ]
                xs = [point[0] for point in corners]
                ys = [point[1] for point in corners]
                bounds = [min(xs), min(ys), max(xs), max(ys)]
    except Exception:
        geo_transform = None
        bounds = None

    band_types: list[str] = []
    for band_index in range(1, min(int(dataset.RasterCount or 0), 32) + 1):
        try:
            band = dataset.GetRasterBand(band_index)
            if band is not None:
                band_types.append(gdal.GetDataTypeName(band.DataType))
        except Exception:
            continue

    unique_band_types = sorted({band_type for band_type in band_types if band_type})
    if len(unique_band_types) == 1:
        dtype = unique_band_types[0]
    elif unique_band_types:
        dtype = f"Mixed ({', '.join(unique_band_types)})"
    else:
        dtype = None

    return sanitize_json_payload({
        "crs": normalized_crs,
        "raw_crs": raw_crs,
        "geo_transform": geo_transform,
        "bounds": bounds,
        "bounds_wgs84": reproject_bounds_to_wgs84(bounds, normalized_crs)
        if bounds is not None and normalized_crs is not None
        else None,
        "dtype": dtype,
    })


def _apply_geo_transform(geo_transform: tuple[float, ...], pixel_x: int, pixel_y: int) -> tuple[float, float]:
    origin_x, pixel_width, row_rotation, origin_y, column_rotation, pixel_height = geo_transform
    return (
        origin_x + pixel_x * pixel_width + pixel_y * row_rotation,
        origin_y + pixel_x * column_rotation + pixel_y * pixel_height,
    )


def _discover_single_raster_source(source_path: Path) -> list[dict[str, Any]]:
    try:
        dataset = gdal.Open(str(source_path))
    except Exception:
        return []
    if dataset is None:
        return []
    try:
        if dataset.RasterCount <= 0:
            return []
        return [{
            "name": source_path.stem,
            "description": source_path.name,
            "subdataset_name": None,
            "gdb_item_type": "raster_dataset",
            "processing_status": "discovered",
            "band_count": dataset.RasterCount,
        }]
    finally:
        dataset = None


def _process_vector_child(
    *,
    container_path: Path,
    layer: dict[str, Any],
    work_dir: Path,
    parent_asset_id: str,
    source_container_type: str,
    source_driver: str | None = None,
    child_id: str | None = None,
    source_crs_override: str | None = None,
    report_progress: Callable[[str, float], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    display_name = str(layer.get("source_display_name") or layer.get("name") or "layer")
    source_layer_name = str(layer.get("source_layer_name") or layer.get("name") or display_name)
    child_id = child_id or str(uuid.uuid4())
    base_metadata = _child_metadata(
        source_container_type=source_container_type,
        source_name=display_name,
        source_kind="vector",
        processing_capability="map",
        source_metadata=layer,
    )
    geometry_family = str(base_metadata.get("geometry_family") or "unknown_or_mixed")
    if geometry_family == "unknown_or_mixed":
        message = _mixed_geometry_message(base_metadata.get("original_geometry_types") or base_metadata.get("geometry_types"))
        item = {
            **base_metadata,
            "asset_id": child_id,
            "processing_capability": "metadata_only",
            "processing_status": "metadata_only",
            "processing_error_code": "unsupported_mixed_geometry",
            "processing_error": message,
            "map_disabled_reason": "unsupported_mixed_geometry",
        }
        return [_metadata_artifact(item, work_dir, parent_asset_id, child_id, display_name, child_kind=AssetKind.VECTOR.value)], sanitize_json_payload(item)

    if not layer.get("crs"):
        message = "This layer has no coordinate reference system (CRS). Assign a CRS to continue processing."
        item = {
            **base_metadata,
            "asset_id": child_id,
            "processing_status": "action_required",
            "processing_error_code": "missing_crs",
            "processing_error": message,
        }
        return [
            _metadata_artifact(
                item,
                work_dir,
                parent_asset_id,
                child_id,
                display_name,
                asset_status=AssetStatus.ACTION_REQUIRED.value,
                child_kind=AssetKind.VECTOR.value,
                blocking_issues=[
                    make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, message)
                ],
            )
        ], item

    try:
        child_dir = _child_work_dir(work_dir, display_name, child_id)
        vector_source_path = container_path
        vector_source_layer = source_layer_name
        cleanup_source = False
        if source_driver:
            vector_source_path, vector_source_layer = _copy_ogr_layer_to_gpkg(
                source_path=container_path,
                layer_name=source_layer_name,
                output_path=child_dir / f"{sanitize_filename(display_name) or 'layer'}.gpkg",
                source_driver=source_driver,
            )
            cleanup_source = True
        result = preprocess_vector_asset(
            file_path=vector_source_path,
            optimized_dir=child_dir,
            root_asset_id=child_id,
            asset_name=display_name,
            asset_display_name=display_name,
            source_crs_override=source_crs_override,
            pmtiles_dir=child_dir,
            report_progress=report_progress,
        )
        child_success_metadata = sanitize_json_payload({
            **base_metadata,
            "processing_status": "ready",
            "geometry_family": geometry_family,
            "original_geometry_types": base_metadata.get("original_geometry_types") or base_metadata.get("geometry_types") or [],
        })
        artifacts = _enrich_child_artifacts(
            result.artifacts,
            child_id=child_id,
            parent_asset_id=parent_asset_id,
            child_name=display_name,
            child_kind=AssetKind.VECTOR.value,
            child_metadata=child_success_metadata,
        )
        item = {
            **child_success_metadata,
            "asset_id": child_id,
        }
        return artifacts, sanitize_json_payload(item)
    except Exception as exc:
        logger.warning("container_vector_child_failed", layer=display_name, error=str(exc), exc_info=True)
        error_code = _vector_child_error_code(exc)
        processing_status = "empty" if error_code == "empty_feature_class" else "failed"
        item = {
            **base_metadata,
            "asset_id": child_id,
            "processing_capability": "metadata_only",
            "processing_status": processing_status,
            "processing_error_code": error_code,
            "processing_error": _vector_child_user_message(error_code, exc),
            "map_disabled_reason": error_code,
        }
        return [
            _metadata_artifact(
                item,
                work_dir,
                parent_asset_id,
                child_id,
                display_name,
                child_kind=AssetKind.VECTOR.value,
            )
        ], sanitize_json_payload(item)


def _process_table_child(
    *,
    container_path: Path,
    layer: dict[str, Any],
    work_dir: Path,
    parent_asset_id: str,
    source_container_type: str,
    source_driver: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    display_name = str(layer.get("source_display_name") or layer.get("name") or "table")
    source_layer_name = str(layer.get("source_layer_name") or layer.get("name") or display_name)
    child_id = str(uuid.uuid4())
    child_dir = _child_work_dir(work_dir, display_name, child_id)
    out_path = child_dir / f"{sanitize_filename(display_name) or 'table'}.parquet"
    base_metadata = _child_metadata(
        source_container_type=source_container_type,
        source_name=display_name,
        source_kind="table",
        processing_capability="table",
        source_metadata=layer,
    )
    try:
        table_source_path = container_path
        table_source_layer = source_layer_name
        if source_driver:
            table_source_path, table_source_layer = _copy_ogr_layer_to_gpkg(
                source_path=container_path,
                layer_name=source_layer_name,
                output_path=child_dir / f"{sanitize_filename(display_name) or 'table'}.gpkg",
                source_driver=source_driver,
            )
        df = pyogrio.read_dataframe(str(table_source_path), layer=table_source_layer, read_geometry=False)
        df.to_parquet(out_path, index=False)
        asset_metadata = {**base_metadata, **extract_tabular_metadata(out_path)}
        artifact = {
            "path": str(out_path),
            "asset_id": child_id,
            "name": display_name,
            "file_format": "parquet",
            "purpose": "data",
            "kind": AssetKind.TABULAR.value,
            "asset_metadata": sanitize_json_payload(asset_metadata),
            "file_metadata": {"source_layer_name": source_layer_name},
        }
        artifacts = _enrich_child_artifacts(
            [artifact],
            child_id=child_id,
            parent_asset_id=parent_asset_id,
            child_name=display_name,
            child_kind=AssetKind.TABULAR.value,
            child_metadata=asset_metadata,
        )
        item = {**asset_metadata, "asset_id": child_id, "processing_status": "ready"}
        return artifacts, sanitize_json_payload(item)
    except Exception as exc:
        logger.warning("container_table_child_failed", layer=display_name, error=str(exc), exc_info=True)
        item = {
            **base_metadata,
            "asset_id": child_id,
            "processing_capability": "metadata_only",
            "processing_status": "failed",
            "processing_error_code": "table_conversion_failed",
            "processing_error": str(exc),
        }
        return [_metadata_artifact(item, work_dir, parent_asset_id, child_id, display_name)], sanitize_json_payload(item)


def _process_metadata_child(
    *,
    layer: dict[str, Any],
    container_path: Path | None = None,
    work_dir: Path,
    parent_asset_id: str,
    source_container_type: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    layer_name = str(layer.get("source_display_name") or layer.get("name") or "metadata")
    child_id = str(uuid.uuid4())
    metadata = _child_metadata(
        source_container_type=source_container_type,
        source_name=layer_name,
        source_kind="metadata",
        processing_capability="metadata_only",
        source_metadata=layer,
    )
    item = {
        **metadata,
        "asset_id": child_id,
        "processing_capability": "metadata_only",
        "processing_status": layer.get("processing_status") or "metadata_only",
        "processing_error_code": layer.get("processing_error_code"),
    }
    artifacts: list[dict[str, Any]] = []
    attachment_package = None
    if (
        source_container_type == "filegdb"
        and layer.get("gdb_item_type") == "attachment_table"
        and container_path is not None
    ):
        attachment_package = _extract_filegdb_attachment_package(
            gdb_path=container_path,
            layer_name=str(layer.get("source_layer_name") or layer.get("name") or layer_name),
            output_dir=_child_work_dir(work_dir, layer_name, child_id),
        )
        if attachment_package:
            item.update({
                "attachment_count": attachment_package["attachment_count"],
                "attachment_download_available": True,
                "attachment_manifest": attachment_package["attachments"],
            })
            artifacts.append({
                "path": str(attachment_package["zip_path"]),
                "asset_id": child_id,
                "name": layer_name,
                "file_format": "zip",
                "purpose": "data",
                "kind": AssetKind.OTHER.value,
                "root_asset_id": parent_asset_id,
                "parent_asset_id": parent_asset_id,
                "container_asset_id": parent_asset_id,
                "asset_role": ASSET_ROLE_CONTAINER_CHILD,
                "asset_metadata": sanitize_json_payload(item),
                "file_metadata": {
                    "system_prepared_artifact": "container_attachment_package",
                    "container_asset_id": parent_asset_id,
                    "container_child_asset_id": child_id,
                    "source_layer_name": item.get("source_layer_name"),
                    "attachment_count": attachment_package["attachment_count"],
                },
            })
    artifacts.append(
        _metadata_artifact(
            item,
            work_dir,
            parent_asset_id,
            child_id,
            layer_name,
            file_purpose="metadata" if attachment_package else "data",
        )
    )
    return artifacts, sanitize_json_payload(item)


def _extract_filegdb_attachment_package(
    *,
    gdb_path: Path,
    layer_name: str,
    output_dir: Path,
    max_attachments: int = 10000,
) -> dict[str, Any] | None:
    dataset = gdal.OpenEx(
        str(gdb_path),
        gdal.OF_VECTOR,
        allowed_drivers=[FILEGDB_DRIVER],
        open_options=[FILEGDB_LIST_ALL_TABLES_OPTION],
    )
    if dataset is None:
        return None
    try:
        layer = dataset.GetLayerByName(layer_name)
        if layer is None:
            return None
        definition = layer.GetLayerDefn()
        field_names = [
            definition.GetFieldDefn(index).GetName()
            for index in range(definition.GetFieldCount())
        ]
        binary_field = _find_first_field(field_names, ["DATA", "ATT_DATA", "BLOB", "CONTENT"])
        if not binary_field:
            return None
        binary_field_index = field_names.index(binary_field)
        name_field = _find_first_field(field_names, ["ATT_NAME", "FILENAME", "FILE_NAME", "NAME"])
        content_type_field = _find_first_field(field_names, ["CONTENT_TYPE", "MIME_TYPE", "ATTACHMENT_CONTENT_TYPE"])
        rel_field = _find_first_field(field_names, ["REL_OBJECTID", "REL_GLOBALID", "PARENTGLOBALID"])
        id_field = _find_first_field(field_names, ["ATTACHMENTID", "OBJECTID", "GLOBALID"])

        output_dir.mkdir(parents=True, exist_ok=True)
        zip_path = output_dir / f"{sanitize_filename(layer_name) or 'attachments'}_attachments.zip"
        attachments: list[dict[str, Any]] = []
        used_names: set[str] = set()
        layer.ResetReading()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for index, feature in enumerate(layer):
                if index >= max_attachments:
                    break
                data = _feature_binary_value(feature, binary_field, binary_field_index)
                if not data:
                    continue
                raw_name = _feature_field_value(feature, name_field) if name_field else None
                content_type = _feature_field_value(feature, content_type_field) if content_type_field else None
                filename = _safe_attachment_filename(raw_name, content_type, index + 1, used_names)
                rel_value = _feature_field_value(feature, rel_field) if rel_field else None
                attachment_id = _feature_field_value(feature, id_field) if id_field else None
                zf.writestr(f"attachments/{filename}", data)
                attachments.append({
                    "filename": filename,
                    "size_bytes": len(data),
                    "content_type": content_type or mimetypes.guess_type(filename)[0],
                    "relationship_value": rel_value,
                    "attachment_id": attachment_id,
                })
            manifest_csv = _attachment_manifest_csv(attachments)
            zf.writestr("manifest.csv", manifest_csv)
            zf.writestr("manifest.json", json.dumps(attachments, ensure_ascii=False, indent=2))
        if not attachments:
            try:
                zip_path.unlink(missing_ok=True)
            except Exception:
                pass
            return None
        return sanitize_json_payload({
            "zip_path": zip_path,
            "attachment_count": len(attachments),
            "attachments": attachments[:500],
        })
    finally:
        dataset = None


def _find_first_field(field_names: list[str], candidates: list[str]) -> str | None:
    lookup = {name.lower(): name for name in field_names}
    for candidate in candidates:
        matched = lookup.get(candidate.lower())
        if matched:
            return matched
    for name in field_names:
        lowered = name.lower()
        if any(candidate.lower() in lowered for candidate in candidates):
            return name
    return None


def _feature_field_value(feature: ogr.Feature, field_name: str | None) -> Any:
    if not field_name:
        return None
    try:
        return feature.GetField(field_name)
    except Exception:
        return None


def _feature_binary_value(feature: ogr.Feature, field_name: str, field_index: int | None = None) -> bytes | None:
    try:
        if hasattr(feature, "GetFieldAsBinary"):
            value = feature.GetFieldAsBinary(field_index if field_index is not None else field_name)
        else:
            value = feature.GetField(field_name)
    except Exception:
        value = None
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, str):
        return value.encode("utf-8")
    return None


def _safe_attachment_filename(
    raw_name: Any,
    content_type: Any,
    index: int,
    used_names: set[str],
) -> str:
    raw = str(raw_name or "").strip()
    if not raw:
        extension = mimetypes.guess_extension(str(content_type or "")) or ".bin"
        raw = f"attachment_{index}{extension}"
    safe = sanitize_filename(Path(raw).name) or f"attachment_{index}.bin"
    if "." not in safe:
        extension = mimetypes.guess_extension(str(content_type or "")) or ".bin"
        safe = f"{safe}{extension}"
    stem = Path(safe).stem
    suffix = Path(safe).suffix
    candidate = safe
    counter = 2
    while candidate.lower() in used_names:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    used_names.add(candidate.lower())
    return candidate


def _attachment_manifest_csv(attachments: list[dict[str, Any]]) -> str:
    from io import StringIO

    buffer = StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=["filename", "size_bytes", "content_type", "relationship_value", "attachment_id"],
    )
    writer.writeheader()
    for row in attachments:
        writer.writerow({key: row.get(key) for key in writer.fieldnames})
    return buffer.getvalue()


def _copy_ogr_layer_to_gpkg(
    *,
    source_path: Path,
    layer_name: str,
    output_path: Path,
    source_driver: str,
) -> tuple[Path, str]:
    dataset = gdal.OpenEx(
        str(source_path),
        gdal.OF_VECTOR,
        allowed_drivers=[source_driver],
    )
    if dataset is None:
        raise DataValidationError(f"Could not open {source_path.name} with {source_driver}.")

    layer = dataset.GetLayerByName(layer_name)
    if layer is None:
        dataset = None
        raise DataValidationError(f"Could not find layer '{layer_name}' in {source_path.name}.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    driver = ogr.GetDriverByName("GPKG")
    if driver is None:
        dataset = None
        raise DataValidationError("GDAL GeoPackage driver is not available.")
    if output_path.exists():
        driver.DeleteDataSource(str(output_path))

    target_layer_name = sanitize_filename(layer_name).replace(" ", "_") or "layer"
    target = driver.CreateDataSource(str(output_path))
    if target is None:
        dataset = None
        raise DataValidationError(f"Could not create temporary GeoPackage for '{layer_name}'.")
    try:
        copied = target.CopyLayer(layer, target_layer_name)
        if copied is None:
            raise DataValidationError(f"Could not copy layer '{layer_name}' from {source_path.name}.")
    finally:
        target = None
        dataset = None

    return output_path, target_layer_name


def _process_raster_child(
    *,
    source_path: Path,
    subdataset_name: str | None,
    source_name: str,
    work_dir: Path,
    parent_asset_id: str,
    source_container_type: str,
    source_metadata: dict[str, Any],
    child_id: str | None = None,
    source_crs_override: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    child_id = child_id or str(uuid.uuid4())
    base_metadata = _child_metadata(
        source_container_type=source_container_type,
        source_name=source_name,
        source_kind="raster",
        processing_capability="map",
        source_metadata=source_metadata,
    )
    try:
        child_dir = _child_work_dir(work_dir, source_name, child_id)
        result = preprocess_raster_asset(
            file_path=source_path,
            optimized_dir=child_dir,
            root_asset_id=child_id,
            asset_name=source_name,
            subdataset_name=subdataset_name,
            source_crs_override=source_crs_override,
            cleanup_source=False,
            output_stem=sanitize_filename(source_name) or None,
        )
        converted_metadata = getattr(result.artifact, "asset_metadata", None) or {}
        child_metadata = sanitize_json_payload({**base_metadata, **converted_metadata})
        artifacts = _enrich_child_artifacts(
            result.artifacts,
            child_id=child_id,
            parent_asset_id=parent_asset_id,
            child_name=source_name,
            child_kind=AssetKind.RASTER.value,
            child_metadata=child_metadata,
        )
        item = {**child_metadata, "asset_id": child_id, "processing_status": "ready"}
        return artifacts, sanitize_json_payload(item)
    except Exception as exc:
        if _is_missing_crs_error(exc):
            message = "This raster has no coordinate reference system (CRS). Assign a CRS to continue processing."
            logger.info(
                "container_raster_child_requires_crs",
                raster=source_name,
                error=str(exc),
            )
            item = {
                **base_metadata,
                "asset_id": child_id,
                "processing_status": "action_required",
                "processing_error_code": "missing_crs",
                "processing_error": message,
            }
            return (
                [
                    _metadata_artifact(
                        item,
                        work_dir,
                        parent_asset_id,
                        child_id,
                        source_name,
                        asset_status=AssetStatus.ACTION_REQUIRED.value,
                        child_kind=AssetKind.RASTER.value,
                        blocking_issues=[
                            make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, message)
                        ],
                    )
                ],
                sanitize_json_payload(item),
            )
        logger.warning("container_raster_child_failed", raster=source_name, error=str(exc), exc_info=True)
        error_code = _raster_child_error_code(exc)
        item = {
            **base_metadata,
            "asset_id": child_id,
            "processing_capability": "metadata_only",
            "processing_status": "failed",
            "processing_error_code": error_code,
            "processing_error": _raster_child_user_message(error_code, exc),
        }
        return (
            [_metadata_artifact(item, work_dir, parent_asset_id, child_id, source_name)],
            sanitize_json_payload(item),
        )


def _is_missing_crs_error(exc: Exception) -> bool:
    if not isinstance(exc, DataValidationError):
        return False
    message = str(exc).lower()
    return (
        "coordinate reference system" in message
        or "assign a crs" in message
        or "missing_crs" in message
    )


def _metadata_artifact(
    metadata: dict[str, Any],
    work_dir: Path,
    parent_asset_id: str,
    child_id: str,
    name: str,
    *,
    asset_status: str | None = None,
    child_kind: str | None = None,
    blocking_issues: list[dict[str, Any]] | None = None,
    file_purpose: str = "data",
) -> dict[str, Any]:
    child_dir = _child_work_dir(work_dir, name, child_id)
    out_path = child_dir / f"{sanitize_filename(name) or 'metadata'}_metadata.csv"
    rows = [
        ("name", metadata.get("source_display_name") or metadata.get("source_layer_name") or metadata.get("source_subdataset_name") or name),
        ("status", metadata.get("processing_status")),
        ("capability", metadata.get("processing_capability")),
        ("error_code", metadata.get("processing_error_code")),
        ("error", metadata.get("processing_error")),
        ("metadata_json", json.dumps(sanitize_json_payload(metadata), ensure_ascii=False)),
    ]
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["key", "value"])
        writer.writerows(rows)

    return {
        "path": str(out_path),
        "asset_id": child_id,
        "name": name,
        "file_format": "csv",
        "purpose": file_purpose,
        "kind": child_kind or AssetKind.OTHER.value,
        "asset_status": asset_status,
        "blocking_issues": blocking_issues,
        "root_asset_id": parent_asset_id,
        "parent_asset_id": parent_asset_id,
        "container_asset_id": parent_asset_id,
        "asset_role": ASSET_ROLE_CONTAINER_CHILD,
        "asset_metadata": sanitize_json_payload(metadata),
        "file_metadata": {
            "system_prepared_artifact": "container_preprocess_child",
            "container_asset_id": parent_asset_id,
            "container_child_asset_id": child_id,
            "container_metadata_item": True,
            "source_layer_name": metadata.get("source_layer_name"),
            "source_subdataset_name": metadata.get("source_subdataset_name"),
        },
    }


def _enrich_child_artifacts(
    artifacts: list[dict[str, Any]],
    *,
    child_id: str,
    parent_asset_id: str,
    child_name: str,
    child_kind: str,
    child_metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    enriched = []
    for artifact in artifacts:
        current_meta = dict(artifact.get("asset_metadata") or {})
        artifact["asset_id"] = child_id
        artifact["name"] = child_name
        artifact["kind"] = child_kind
        artifact["root_asset_id"] = parent_asset_id
        artifact["parent_asset_id"] = parent_asset_id
        artifact["container_asset_id"] = parent_asset_id
        artifact["asset_role"] = ASSET_ROLE_CONTAINER_CHILD
        artifact["asset_metadata"] = sanitize_json_payload({**child_metadata, **current_meta})
        file_meta = dict(artifact.get("file_metadata") or artifact.get("metadata") or {})
        file_meta.setdefault("source_layer_name", child_metadata.get("source_layer_name"))
        file_meta.setdefault("source_subdataset_name", child_metadata.get("source_subdataset_name"))
        file_meta.setdefault("system_prepared_artifact", "container_preprocess_child")
        file_meta.setdefault("container_asset_id", parent_asset_id)
        file_meta.setdefault("container_child_asset_id", child_id)
        artifact["file_metadata"] = sanitize_json_payload(file_meta)
        enriched.append(artifact)
    return enriched


def _child_metadata(
    *,
    source_container_type: str,
    source_name: str,
    source_kind: str,
    processing_capability: str,
    source_metadata: dict[str, Any],
) -> dict[str, Any]:
    key = "source_subdataset_name" if source_kind == "raster" else "source_layer_name"
    source_reference = (
        source_metadata.get(key)
        or source_metadata.get("subdataset_name")
        or source_metadata.get("source_layer_name")
        or source_name
    )
    metadata = {
        "container_type": source_container_type,
        key: source_reference,
        "source_name": source_name,
        "source_kind": source_kind,
        "source_display_name": source_metadata.get("source_display_name") or source_name,
        "source_group_path": source_metadata.get("source_group_path"),
        "gdb_item_type": source_metadata.get("gdb_item_type"),
        "processing_capability": processing_capability,
        "processing_status": source_metadata.get("processing_status") or "discovered",
    }
    for field in (
        "driver", "geometry_types", "crs", "feature_count", "bounds_wgs84",
        "schema", "description", "raw_geometry_type", "embedded_file_path",
        "band_count", "subdataset_name", "width", "height", "dtype", "bounds",
        "geo_transform",
        "filegdb_catalog_item", "filegdb_domains", "filegdb_field_domains", "filegdb_subtypes",
        "filegdb_relationships", "has_attachments", "attachment_count",
        "attachment_table_name", "geometry_family", "original_geometry_types",
        "fields", "subtype_field_domains", "domain_validation",
    ):
        if source_metadata.get(field) is not None:
            metadata[field] = source_metadata[field]
    return sanitize_json_payload(metadata)


def _build_parent_metadata(
    *,
    container_type: str,
    source_filename: str,
    manifest: list[dict[str, Any]],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    counts = _container_manifest_counts(manifest)
    return sanitize_json_payload({
        "container_type": container_type,
        "file_format": container_type,
        "source_filename": source_filename,
        "processing_capability": "container",
        "container_manifest": manifest,
        **counts,
        **(extra or {}),
    })


def _container_warnings(
    *,
    manifest: list[dict[str, Any]],
    ignored_package_files: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    if ignored_package_files:
        warnings.append({
            "code": "ignored_loose_filegdb_package_files",
            "message": "Archive contains extra files outside FileGDB catalog; they were ignored.",
            "count": len(ignored_package_files),
        })
    mixed_children = [
        item for item in manifest
        if item.get("processing_error_code") == "unsupported_mixed_geometry"
    ]
    if mixed_children:
        warnings.append({
            "code": "unsupported_mixed_geometry_children",
            "message": "Some layers have mixed or unsupported geometry families and were kept as metadata only.",
            "count": len(mixed_children),
            "layers": [
                item.get("source_display_name") or item.get("source_layer_name") or item.get("source_name")
                for item in mixed_children[:50]
            ],
        })
    unsupported_rasters = [
        item for item in manifest
        if str(item.get("processing_error_code") or "").startswith("unsupported_gdb_raster")
    ]
    if unsupported_rasters:
        warnings.append({
            "code": "unsupported_gdb_raster_children",
            "message": "Some GDB raster datasets were discovered but this runtime could not render them.",
            "count": len(unsupported_rasters),
        })
    return sanitize_json_payload(warnings)


def _container_manifest_counts(manifest: list[dict[str, Any]]) -> dict[str, Any]:
    usable = [
        item for item in manifest
        if item.get("processing_capability") in {"map", "table"} and item.get("processing_status") == "ready"
    ]
    failed = [item for item in manifest if item.get("processing_status") == "failed"]
    action_required = [item for item in manifest if item.get("processing_status") == "action_required"]
    metadata_only = [item for item in manifest if item.get("processing_capability") == "metadata_only"]
    vector_children = [
        item for item in manifest
        if item.get("source_kind") == "vector" or item.get("gdb_item_type") == "feature_class"
    ]
    raster_children = [
        item for item in manifest
        if item.get("source_kind") == "raster" or "raster" in str(item.get("gdb_item_type") or "").lower()
    ]
    table_children = [
        item for item in manifest
        if item.get("source_kind") in {"table", "tabular"} or item.get("gdb_item_type") == "table"
    ]
    advanced_metadata = [
        item for item in metadata_only
        if item.get("processing_error_code") in {
            "unsupported_gdb_object",
            "gdb_relationship_metadata",
            "filegdb_attachment_metadata",
        }
    ]
    status = _container_processing_status(
        total=len(manifest),
        usable_count=len(usable),
        failed_count=len(failed),
        action_required_count=len(action_required),
        metadata_only_count=len(metadata_only),
    )
    return {
        "container_processing_status": status,
        "container_child_count": len(manifest),
        "container_usable_child_count": len(usable),
        "container_failed_child_count": len(failed),
        "container_action_required_child_count": len(action_required),
        "container_metadata_only_count": len(metadata_only),
        "container_vector_child_count": len(vector_children),
        "container_raster_child_count": len(raster_children),
        "container_table_child_count": len(table_children),
        "container_advanced_metadata_count": len(advanced_metadata),
    }


def _container_processing_status(
    *,
    total: int,
    usable_count: int,
    failed_count: int,
    action_required_count: int,
    metadata_only_count: int,
) -> str:
    if total <= 0:
        return "metadata_only"
    if usable_count and (failed_count or action_required_count or metadata_only_count):
        return "ready_with_children"
    if usable_count:
        return "ready"
    if action_required_count:
        return "action_required"
    if failed_count and failed_count == total:
        return "failed"
    return "metadata_only"


def _normalize_geometry_types(raw: Any) -> list[str]:
    values = raw if isinstance(raw, list) else [raw] if raw else []
    result = []
    for value in values:
        text = str(value or "").strip()
        if not text or text.lower() in {"none", "unknown", "null"}:
            continue
        result.append(text)
    return result


def _geometry_family_metadata(raw_geometry_types: Any) -> dict[str, Any]:
    original_geometry_types = _normalize_geometry_types(raw_geometry_types)
    families = {
        _geometry_family_for_type(geometry_type)
        for geometry_type in original_geometry_types
    }
    families.discard(None)
    if not original_geometry_types or len(families) != 1:
        family = "unknown_or_mixed"
    else:
        family = families.pop()
    return {
        "original_geometry_types": original_geometry_types,
        "geometry_family": family,
    }


def _geometry_family_for_type(geometry_type: Any) -> str | None:
    text = _canonical_geometry_type_name(geometry_type)
    if not text or text in {"none", "unknown", "geometrycollection"}:
        return None
    if text in POINT_GEOMETRY_TYPES:
        return "point_family"
    if text in LINE_GEOMETRY_TYPES:
        return "line_family"
    if text in POLYGON_GEOMETRY_TYPES:
        return "polygon_family"
    return None


def _canonical_geometry_type_name(geometry_type: Any) -> str:
    text = str(geometry_type or "").strip().lower()
    if not text:
        return ""

    text = text.replace("_", " ").replace("-", " ")
    tokens = [token for token in text.split() if token]
    dimension_tokens = {"2d", "2.5d", "25d", "3d", "z", "m", "zm", "measured"}
    tokens = [token for token in tokens if token not in dimension_tokens]
    text = "".join(ch for ch in "".join(tokens) if ch.isalnum())

    aliases = {
        "multipoint": "multipoint",
        "multilinestring": "multilinestring",
        "multilinestring25d": "multilinestring",
        "multipolygon": "multipolygon",
        "linestring": "linestring",
        "linearring": "linearring",
        "geometrycollection": "geometrycollection",
    }
    return aliases.get(text, text)


def _mixed_geometry_message(geometry_types: Any) -> str:
    types = _normalize_geometry_types(geometry_types)
    suffix = f": {', '.join(types)}" if types else "."
    return "Layer has mixed or unsupported geometry families and cannot be safely prepared for map rendering" + suffix


def _vector_child_error_code(exc: Exception) -> str:
    message = str(exc).lower()
    if "contains 0 spatial features" in message or "empty vector datasets" in message:
        return "empty_feature_class"
    if "unexpected geometry type after merge" in message or "mixed geometry" in message:
        return "unsupported_mixed_geometry"
    if "no valid lines after merge" in message:
        return "unsupported_line_merge_result"
    return getattr(exc, "failure_code", None) or "vector_conversion_failed"


def _vector_child_user_message(error_code: str, exc: Exception) -> str:
    if error_code == "empty_feature_class":
        return "Feature class is empty, so there are no features to render on the map."
    if error_code == "unsupported_mixed_geometry":
        return "Layer geometry could not be normalized for map rendering."
    if error_code == "unsupported_line_merge_result":
        return "Layer line geometry could not be normalized for map rendering."
    return str(exc)


def _raster_child_error_code(exc: Exception) -> str:
    message = str(exc).lower()
    if "openfilegdb" in message or "filegdb" in message or "subdataset" in message:
        return "unsupported_gdb_raster_runtime"
    return getattr(exc, "failure_code", None) or "raster_conversion_failed"


def _raster_child_user_message(error_code: str, exc: Exception) -> str:
    if error_code == "unsupported_gdb_raster_runtime":
        return "Raster dataset discovered but runtime does not support rendering this type yet."
    return str(exc)


def _is_spatial_geometry_type(value: Any) -> bool:
    return bool(_normalize_geometry_types(value))


def _subdataset_display_name(name: str, *, fallback: str) -> str:
    if not name:
        return fallback
    tail = name.split(":")[-1].strip("\"'")
    return tail or fallback


def _child_work_dir(work_dir: Path, name: str, child_id: str) -> Path:
    path = work_dir / f"{sanitize_filename(name).replace(' ', '_') or 'child'}_{child_id[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _source_path_from_item(item: dict[str, Any], *, fallback: Path) -> Path:
    raw_path = item.get("_source_path")
    if raw_path:
        return Path(str(raw_path))
    return fallback


def _noop_report(_: str, __: float) -> None:
    return None
