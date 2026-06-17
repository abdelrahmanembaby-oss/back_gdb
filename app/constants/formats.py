from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set, FrozenSet, Any
from app.constants.assets import AssetKind

@dataclass(frozen=True)
class FormatConfig:
    format_id: str
    display_name: str
    description: str
    kind: AssetKind
    
    # ── Capabilities ──────────────────────────────────────────────────────────
    can_ingest: bool
    can_export: bool
    
    # ── Ingestion / Bundling Rules ────────────────────────────────────────────
    primary_extension: str
    alternate_extensions: List[str] = field(default_factory=list)
    required_extensions: List[str] = field(default_factory=list)
    optional_extensions: List[str] = field(default_factory=list)
    required_one_of_extensions: List[str] = field(default_factory=list)
    compound_extensions: List[str] = field(default_factory=list)
    is_directory: bool = False

    # ── Export / GDAL Rules ───────────────────────────────────────────────────
    gdal_driver: Optional[str] = None
    mime_type: Optional[str] = None
    export_extension: Optional[str] = None
    is_archive: bool = False
    force_wgs84: bool = False
    export_kinds: List[str] = field(default_factory=list)

    def supports_kind(self, asset_kind: str | AssetKind) -> bool:
        """Check if this format supports a specific asset kind."""
        k = getattr(asset_kind, "value", asset_kind)
        if self.export_kinds:
            return str(k) in set(self.export_kinds)
        my_k = getattr(self.kind, "value", self.kind)
        if my_k == "other":
            return k in ("vector", "tabular")
        return k == my_k

FORMAT_REGISTRY: Dict[str, FormatConfig] = {
    # ── MOST COMMON ──────────────────────────────────────────────────────────
    "geotiff": FormatConfig(
        format_id="geotiff",
        display_name="GeoTIFF",
        description="Full resolution Cloud Optimized GeoTIFF (COG).",
        kind=AssetKind.RASTER,
        can_ingest=True,
        can_export=True,
        primary_extension=".tif",
        alternate_extensions=[".tiff"],
        optional_extensions=[".tfw", ".tifw", ".wld", ".prj"],
        compound_extensions=[".aux.xml", ".ovr"],
        gdal_driver="GTiff",
        mime_type="image/tiff",
        export_extension=".tif",
    ),
    "cog": FormatConfig(
        format_id="cog",
        display_name="Cloud Optimized GeoTIFF",
        description="Internally generated COG — output-only, not user-ingestible.",
        kind=AssetKind.RASTER,
        can_ingest=False,
        can_export=False,
        primary_extension=".tif",
        alternate_extensions=[".tiff"],
        compound_extensions=[".aux.xml", ".ovr"],
        gdal_driver="GTiff",
        mime_type="image/tiff",
    ),
    "shapefile": FormatConfig(
        format_id="shapefile",
        display_name="Shapefile",
        description="ESRI Shapefile — delivered as a zip.",
        kind=AssetKind.VECTOR,
        can_ingest=True,
        can_export=True,
        primary_extension=".shp",
        required_extensions=[".shx", ".dbf", ".prj"],
        compound_extensions=[".shp.xml"],
        optional_extensions=[".sbn", ".sbx", ".fbn", ".fbx", ".ain", ".aih", ".atx", ".ixs", ".mxs", ".xml", ".cpg"],
        gdal_driver="ESRI Shapefile",
        mime_type="application/zip",
        export_extension=".zip",
        is_archive=True,
    ),
    "geojson": FormatConfig(
        format_id="geojson",
        display_name="GeoJSON",
        description="Open standard, works everywhere.",
        kind=AssetKind.VECTOR,
        can_ingest=True,
        can_export=True,
        primary_extension=".geojson",
        alternate_extensions=[".json"],
        gdal_driver="GeoJSON",
        mime_type="application/json",
        export_extension=".geojson",
        force_wgs84=True,
    ),
    "csv": FormatConfig(
        format_id="csv",
        display_name="CSV/TSV",
        description="Comma separated values.",
        kind=AssetKind.TABULAR,
        can_ingest=True,
        can_export=True,
        primary_extension=".csv",
        alternate_extensions=[".tsv"],
        mime_type="text/csv",
        export_extension=".csv",
        export_kinds=["tabular"],
    ),

    # ── ADVANCED / POWER USER ─────────────────────────────────────────────────
    "geoparquet": FormatConfig(
        format_id="geoparquet",
        display_name="GeoParquet",
        description="Native high-performance vector format.",
        kind=AssetKind.VECTOR,
        can_ingest=False,
        can_export=True,
        primary_extension=".parquet",
        gdal_driver="Parquet",
        mime_type="application/vnd.apache.parquet",
        export_extension=".parquet",
    ),
    "flatgeobuf": FormatConfig(
        format_id="flatgeobuf",
        display_name="FlatGeobuf",
        description="Optimized for streaming large datasets.",
        kind=AssetKind.VECTOR,
        can_ingest=True,
        can_export=True,
        primary_extension=".fgb",
        alternate_extensions=[".flatgeobuf"],
        gdal_driver="FlatGeobuf",
        mime_type="application/octet-stream",
        export_extension=".fgb",
    ),
    "parquet": FormatConfig(
        format_id="parquet",
        display_name="Parquet",
        description="Apache Parquet tabular format.",
        kind=AssetKind.OTHER, # Scout promotes to VECTOR or TABULAR
        can_ingest=True,
        can_export=True,
        primary_extension=".parquet",
        mime_type="application/vnd.apache.parquet",
        export_extension=".parquet",
        export_kinds=["tabular"],
    ),

    # ── NICHE / GEOREFERENCED IMAGE ───────────────────────────────────────────
    "png": FormatConfig(
        format_id="png",
        display_name="PNG",
        description="Georeferenced PNG — requires a world file (.pgw / .wld) for spatial reference.",
        kind=AssetKind.RASTER,
        can_ingest=False,
        can_export=True,
        primary_extension=".png",
        required_one_of_extensions=[".pgw", ".pngw", ".wld"],
        compound_extensions=[".aux.xml"],
        gdal_driver="PNG",
        mime_type="image/png",
        export_extension=".zip",
        is_archive=True,
    ),
    "jpeg": FormatConfig(
        format_id="jpeg",
        display_name="JPEG",
        description="Georeferenced JPEG — requires a world file (.jgw / .wld) for spatial reference.",
        kind=AssetKind.RASTER,
        can_ingest=False,
        can_export=True,
        primary_extension=".jpg",
        alternate_extensions=[".jpeg"],
        required_one_of_extensions=[".jgw", ".jpgw", ".jpegw", ".wld"],
        compound_extensions=[".aux.xml"],
        gdal_driver="JPEG",
        mime_type="image/jpeg",
        export_extension=".zip",
        is_archive=True,
    ),

    "kml": FormatConfig(
        format_id="kml",
        display_name="KML",
        description="Google Earth / Maps compatible.",
        kind=AssetKind.VECTOR,
        can_ingest=True,
        can_export=True,
        primary_extension=".kml",
        gdal_driver="KML",
        mime_type="application/vnd.google-earth.kml+xml",
        export_extension=".kml",
        force_wgs84=True,
    ),
    "filegdb": FormatConfig(
        format_id="filegdb",
        display_name="File Geodatabase (GDB ZIP)",
        description="Esri File Geodatabase package. Upload a .zip containing one .gdb folder.",
        kind=AssetKind.OTHER,
        can_ingest=True,
        can_export=False,
        primary_extension=".zip",
        gdal_driver="OpenFileGDB",
        mime_type="application/zip",
        export_extension=".zip",
        is_archive=True,
    ),
    "netcdf": FormatConfig(
        format_id="netcdf",
        display_name="NetCDF",
        description="Scientific multidimensional raster dataset.",
        kind=AssetKind.OTHER,
        can_ingest=True,
        can_export=False,
        primary_extension=".nc",
        alternate_extensions=[".nc4", ".cdf"],
        gdal_driver="netCDF",
        mime_type="application/x-netcdf",
    ),
    "zarr": FormatConfig(
        format_id="zarr",
        display_name="Zarr ZIP",
        description="Zarr dataset package. Upload a .zip containing one .zarr folder.",
        kind=AssetKind.OTHER,
        can_ingest=True,
        can_export=False,
        primary_extension=".zip",
        gdal_driver="Zarr",
        mime_type="application/zip",
        is_archive=True,
    ),
}

STRUCTURED_CONTAINER_FORMATS: FrozenSet[str] = frozenset({
    "filegdb",
    "netcdf",
    "zarr",
})

# ── Metadata extraction behaviour ──────────────────────────────────────────

# Formats where GDAL must stream and parse the entire file to produce a
# feature count. On cloud storage (GCS /vsigs/) this means downloading the
# whole file.
METADATA_SLOW_SCAN_FORMATS: FrozenSet[str] = frozenset({
    "geojson",
    "kml",
})

# ── Tool Artifacts ──────────────────────────────────────────────────────────

TOOL_OUTPUT_RULE_IDS: FrozenSet[str] = frozenset({
    "geotiff",
    "geoparquet",
    "csv",
    "jpeg",
    "png",
})

TOOL_OUTPUT_EXTRA_EXTENSIONS: FrozenSet[str] = frozenset({
    ".pmtiles",
})

def get_allowed_tool_output_extensions() -> Set[str]:
    """Return the set of extensions allowed for tool artifacts."""
    allowed = {
        FORMAT_REGISTRY[rid].primary_extension
        for rid in TOOL_OUTPUT_RULE_IDS
        if rid in FORMAT_REGISTRY
    }
    # Add alternates manually where needed
    if "geotiff" in FORMAT_REGISTRY:
        allowed.add(".tiff")
    
    return allowed | TOOL_OUTPUT_EXTRA_EXTENSIONS

# ── Helper Functions ────────────────────────────────────────────────────────

def get_format(format_id: str) -> Optional[FormatConfig]:
    return FORMAT_REGISTRY.get(format_id)

def get_rule_for_extension(ext: str) -> Optional[FormatConfig]:
    ext = ext.lower()
    for f in FORMAT_REGISTRY.values():
        if f.primary_extension == ext or ext in f.alternate_extensions:
            return f
    return None

def get_allowed_extensions() -> Set[str]:
    allowed = set()
    for f in FORMAT_REGISTRY.values():
        if f.can_ingest:
            allowed.add(f.primary_extension)
            allowed.update(f.alternate_extensions)
            allowed.update(f.required_extensions)
            allowed.update(f.optional_extensions)
            allowed.update(f.required_one_of_extensions)
            allowed.update(f.compound_extensions)
    return allowed

def serialize_supported_formats() -> Dict[str, Dict]:
    """Formats for UploadPanel (can_ingest=True)."""
    return {
        f.format_id: {
            "ingestion_type": f.format_id,
            "label": f.display_name,
            "kind": f.kind.value,
            "primaryExt": f.primary_extension,
            "required": f.required_extensions,
            "requiredOneOf": f.required_one_of_extensions,
            "optional": f.optional_extensions,
            "compound": f.compound_extensions,
            "alternatePrimaryExts": f.alternate_extensions,
            "isDirectory": f.is_directory,
            "active": True,
        }
        for f in FORMAT_REGISTRY.values() if f.can_ingest
    }

def serialize_export_formats() -> List[Dict]:
    """Formats for ExportModal (can_export=True)."""
    return [
        {
            "id": f.format_id,
            "label": f.display_name,
            "description": f.description,
            "kinds": f.export_kinds or ([f.kind.value] if f.kind != AssetKind.OTHER else ["vector", "tabular"]),
            "extension": f.export_extension,
        }
        for f in FORMAT_REGISTRY.values() if f.can_export
    ]


def resolve_file_groups(filenames: List[str], ingestion_type: str) -> List[Dict[str, Any]]:
    """Group a flat list of filenames into asset groups based on ingestion rules."""
    from pathlib import Path

    rule = FORMAT_REGISTRY.get(ingestion_type)
    if not rule:
        return []

    primary_exts = {rule.primary_extension.lower()} | {
        e.lower() for e in rule.alternate_extensions
    }
    compound_exts = {e.lower() for e in rule.compound_extensions}

    groups: Dict[str, List[str]] = {}
    for filename in filenames:
        name_lower = filename.lower()
        matched_compound = next((ce for ce in compound_exts if name_lower.endswith(ce)), None)

        if matched_compound:
            base = filename[: -len(matched_compound)]
            for pe in primary_exts:
                if base.lower().endswith(pe):
                    base = base[: -len(pe)]
                    break
            stem = base
        else:
            path = Path(filename)
            ext = path.suffix.lower()
            if ext in primary_exts or ext in rule.required_extensions or ext in rule.optional_extensions or ext in rule.required_one_of_extensions:
                stem = path.stem
            else:
                stem = filename

        if stem not in groups:
            groups[stem] = []
        groups[stem].append(filename)

    result = []
    for stem, group_files in groups.items():
        present_exts = set()
        for f in group_files:
            name_lower = f.lower()
            matched_compound = next((ce for ce in compound_exts if name_lower.endswith(ce)), None)
            if matched_compound:
                present_exts.add(matched_compound)
            else:
                present_exts.add(Path(f).suffix.lower())

        missing = [ext for ext in rule.required_extensions if ext.lower() not in present_exts]
        if rule.required_one_of_extensions:
            one_of_exts = {e.lower() for e in rule.required_one_of_extensions}
            if not present_exts & one_of_exts:
                label = " or ".join(sorted(one_of_exts))
                missing.append(f"one of: {label}")
        has_primary = any(ext in present_exts for ext in primary_exts)
        if not has_primary:
            primary_options = [rule.primary_extension] + list(rule.alternate_extensions)
            missing_primary = " or ".join(primary_options)
            missing = [missing_primary] + missing

        result.append({
            "name": group_files[0] if len(group_files) == 1 else stem,
            "stem": stem,
            "files": group_files,
            "is_complete": has_primary and len(missing) == 0,
            "missing": missing,
            "has_primary": has_primary
        })

    return result


def find_invalid_uploads(filenames: List[str], ingestion_type: Optional[str] = None) -> List[str]:
    """Find filenames with invalid/unsupported extensions."""
    from pathlib import Path

    rule = FORMAT_REGISTRY.get(ingestion_type) if ingestion_type else None
    if rule:
        allowed = {
            rule.primary_extension.lower(),
            *(ext.lower() for ext in rule.alternate_extensions),
            *(ext.lower() for ext in rule.required_extensions),
            *(ext.lower() for ext in rule.optional_extensions),
            *(ext.lower() for ext in rule.required_one_of_extensions),
        }
        active_compound_exts = frozenset(ext.lower() for ext in rule.compound_extensions)
    else:
        allowed = get_allowed_extensions()
        for fmt_id in STRUCTURED_CONTAINER_FORMATS:
            fmt = FORMAT_REGISTRY.get(fmt_id)
            if fmt:
                allowed.discard(fmt.primary_extension.lower())
                for ext in fmt.alternate_extensions:
                    allowed.discard(ext.lower())
        active_compound_exts = frozenset(
            ce.lower() for fmt in FORMAT_REGISTRY.values() for ce in fmt.compound_extensions
        )
    dir_exts = {rule.primary_extension.lower() for rule in FORMAT_REGISTRY.values() if rule.is_directory}

    invalid = []
    for filename in filenames:
        path = Path(filename)
        is_in_allowed_dir = any(Path(part).suffix.lower() in dir_exts for part in path.parts)
        if is_in_allowed_dir:
            continue

        filename_lower = filename.lower()
        if any(filename_lower.endswith(ce) for ce in active_compound_exts):
            continue

        ext = path.suffix.lower()
        if ext not in allowed:
            invalid.append(filename)

    return invalid
