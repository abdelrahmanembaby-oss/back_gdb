from pathlib import Path
from typing import List, Optional, Union
from app.constants.formats import FORMAT_REGISTRY, FormatConfig, get_rule_for_extension
from app.constants.assets import AssetKind

def get_rule(path: Path) -> Optional[FormatConfig]:
    return get_rule_for_extension(path.suffix.lower())

def is_directory_asset(path: Path) -> bool:
    rule = get_rule(path)
    return rule.is_directory if rule else False

def get_potential_sidecars(path: Path) -> List[Path]:
    rule = get_rule(path)
    if not rule or rule.is_directory:
        return []
    regular = [path.with_suffix(ext) for ext in rule.required_extensions + rule.optional_extensions + rule.required_one_of_extensions]
    # Compound extensions are appended to the full filename (e.g. "file.tif" + ".aux.xml" → "file.tif.aux.xml")
    compound = [path.parent / (path.name + ext) for ext in rule.compound_extensions]
    return regular + compound

# Pre-computed at module load for O(1) purpose lookup
_PRIMARY_EXTS: frozenset = frozenset(
    ext
    for rule in FORMAT_REGISTRY.values()
    for ext in [rule.primary_extension, *rule.alternate_extensions]
)
_SIDECAR_EXTS: frozenset = frozenset(
    ext
    for rule in FORMAT_REGISTRY.values()
    for ext in [*rule.required_extensions, *rule.optional_extensions, *rule.required_one_of_extensions]
)
_COMPOUND_SIDECAR_EXTS: frozenset = frozenset(
    ce.lower()
    for rule in FORMAT_REGISTRY.values()
    for ce in rule.compound_extensions
)


def get_preserved_suffix(path_or_name: Union[str, Path]) -> str:
    """Return the suffix that should be preserved for storage/publish naming.

    For compound sidecars such as ``file.tif.aux.xml`` this returns the full
    logical suffix ``.tif.aux.xml`` rather than Path.suffix's trailing ``.xml``.
    For normal files it returns the regular single suffix.
    """
    name = Path(path_or_name).name
    name_lower = name.lower()
    matched_compound = next((ce for ce in _COMPOUND_SIDECAR_EXTS if name_lower.endswith(ce)), None)
    if matched_compound:
        base_name = name[: -len(matched_compound)]
        return f"{Path(base_name).suffix}{matched_compound}"
    return Path(name).suffix


def get_sidecar_download_path(primary_path: Path, sidecar_name: str) -> Path:
    """Return the local filename a sidecar should use beside a primary file.

    Regular sidecars replace the primary suffix (``.png`` -> ``.pgw``).
    Compound sidecars append to the full primary filename
    (``file.tif`` -> ``file.tif.aux.xml``).
    """
    sidecar_name_lower = sidecar_name.lower()
    matched_compound = next((ce for ce in _COMPOUND_SIDECAR_EXTS if sidecar_name_lower.endswith(ce)), None)
    if matched_compound:
        return primary_path.parent / f"{primary_path.name}{matched_compound}"
    return primary_path.with_suffix(Path(sidecar_name).suffix)


def get_logical_extension(path_or_name: Union[str, Path]) -> str:
    """Return the effective extension used for dataset grouping/validation."""
    name = Path(path_or_name).name
    name_lower = name.lower()
    matched_compound = next((ce for ce in _COMPOUND_SIDECAR_EXTS if name_lower.endswith(ce)), None)
    if matched_compound:
        return matched_compound
    return Path(name).suffix.lower()


def get_dataset_group_stem(path_or_name: Union[str, Path], *, primary_exts: set[str]) -> str:
    """Return the logical dataset stem for a primary file or its sidecars.

    Compound sidecars such as ``foo.tif.aux.xml`` map back to the same dataset
    stem as their primary ``foo.tif``.
    """
    name = Path(path_or_name).name
    name_lower = name.lower()
    matched_compound = next((ce for ce in _COMPOUND_SIDECAR_EXTS if name_lower.endswith(ce)), None)
    if matched_compound:
        base = name[: -len(matched_compound)]
        for pe in primary_exts:
            if base.lower().endswith(pe):
                return base[: -len(pe)]
        return base
    return Path(name).stem


def determine_file_format(path: Path) -> str:
    """Determine the canonical file format string from extension/content.

    Used by publish() for automatic format detection.
    Callers that already know the format should pass it explicitly instead.
    """
    suffix = path.suffix.lower()

    # GeoParquet: content detection (reads only Parquet metadata, not data)
    if suffix == ".parquet" and path.exists():
        from app.services.gis.vector.conversion import is_geoparquet
        try:
            if is_geoparquet(path):
                return "geoparquet"
        except Exception as exc:
            from app.core.logging import logger
            logger.warning(
                "GeoParquet detection failed for '%s': %s — treating as plain parquet",
                path.name, exc,
            )

    return get_file_format(path)


def get_export_extension_for_format(file_format: str) -> str:
    """Return the packaged delivery extension for a format (export_extension first).

    Use ONLY for export/download paths where the archive form matters
    (e.g. .zip for PNG/JPEG/Shapefile exports delivered with sidecar files).
    Use get_storage_extension_for_format() for GCS keys, display filenames,
    and anything referring to the physical file on disk.
    """
    from app.constants.formats import get_format

    fmt = get_format(file_format)
    if fmt and fmt.export_extension:
        return fmt.export_extension.lstrip(".")
    if fmt and fmt.primary_extension:
        return fmt.primary_extension.lstrip(".")

    return file_format.lower()


def get_storage_extension_for_format(file_format: str) -> str:
    """Return the raw physical file extension for a format (primary_extension).

    Use for GCS storage keys, display filenames, and anything that refers to
    the actual file on disk — not the packaged export/delivery form.
    """
    from app.constants.formats import get_format

    fmt = get_format(file_format)
    if fmt and fmt.primary_extension:
        return fmt.primary_extension.lstrip(".")

    return file_format.lower()


# Legacy aliases — prefer the explicit names above.
get_extension_for_format = get_export_extension_for_format
get_primary_extension_for_format = get_storage_extension_for_format


def determine_file_purpose(path: Path) -> str:
    """Determine the structural purpose of a user-uploaded file.

    Returns 'sidecar' for companion files (.dbf, .shx, .prj, .aux.xml, etc.) and
    'original' for primary upload files. Tool outputs always have explicit
    purpose ('data' or 'viz') and should not use this function.
    """
    suffix = path.suffix.lower()
    if suffix in _SIDECAR_EXTS:
        return "sidecar"
    name_lower = path.name.lower()
    if any(name_lower.endswith(ce) for ce in _COMPOUND_SIDECAR_EXTS):
        return "sidecar"
    return "original"

def get_file_format_from_extension(path: Path) -> str:
    """Get the data format from extension only — no file I/O.

    Safe to call at upload-init time when the file exists only in cloud storage.
    Content-based detection (COG, GeoParquet) is deferred to the scouter/worker.
    """
    ext = path.suffix.lower().lstrip(".")
    if ext in ["tif", "tiff"]:
        return "geotiff"
    return ext


def get_file_format(path: Path) -> str:
    """Get the specific data format of a file — with content detection.

    Only call this when the file exists on local disk (e.g. from a worker).
    For upload-init use get_file_format_from_extension instead.
    """
    ext = path.suffix.lower().lstrip(".")

    if ext == "parquet":
        from app.services.gis.vector.conversion import is_geoparquet
        try:
            return "geoparquet" if is_geoparquet(path) else "parquet"
        except Exception as exc:
            from app.core.logging import logger
            logger.warning(
                "GeoParquet detection failed for '%s': %s — treating as plain parquet",
                path.name, exc,
            )
            return "parquet"

    if ext in ["tif", "tiff"]:
        from app.services.gis.raster import is_cog
        if not (path.is_absolute() and path.exists()):
            raise FileNotFoundError(
                f"Cannot determine format for '{path.name}': file must be on local disk. "
                "Use get_file_format_from_extension() for files not yet downloaded."
            )
        return "cog" if is_cog(path)[0] else "geotiff"

    return ext

def format_file_size(size_bytes: int) -> str:
    """Format bytes into human-readable string."""
    if size_bytes == 0:
        return "0 B"
    size_name = ("B", "KB", "MB", "GB", "TB")
    i = 0
    while size_bytes >= 1024 and i < len(size_name) - 1:
        size_bytes /= 1024
        i += 1
    return f"{size_bytes:.2f} {size_name[i]}"

def infer_asset_kind(filenames: List[str]) -> AssetKind | None:
    """Determine the high-level logical kind directly from files. Returns None for unsupported extensions."""
    for f in filenames:
        path = Path(f)
        ext = path.suffix.lower()
        
        # Robustness for "hidden" files or sanitized files that start with a dot (e.g. ".parquet")
        if not ext and path.name.startswith(".") and "." in path.name[1:]:
            ext = f".{path.name.split('.')[-1]}".lower()
        
        # Explicit mapping for tile formats not in primary ingestion rules
        if ext == ".pmtiles":
            return AssetKind.VECTOR

        rule = get_rule_for_extension(ext)
        if rule:
            return rule.kind
    return None

def sanitize_filename(name: str) -> str:
    """Standardize a filename for safe cloud storage and URL routing.

    Replaces any non-alphanumeric character (except dots/hyphens) with underscores.
    Supports Unicode/International characters for logical filenames.
    """
    import re
    import unicodedata
    from app.core.logging import logger

    # 1. Normalize Unicode (NFC)
    normalized = unicodedata.normalize("NFC", name)

    # 2. Use Unicode-aware regex to allow letters/digits from any language
    # We strip characters that are dangerous in URLs or shell paths
    # [^\w\s.-] matches anything NOT a Unicode word char, space, dot, or hyphen
    clean = re.sub(r"[^\w\s.-]", "_", normalized)
    
    # 3. Standardize whitespace and hyphens to underscores
    clean = re.sub(r"[\s-]+", "_", clean)
    
    # 4. Strip leading/trailing underscores and dots (except the extension dot)
    final = clean.strip("_")
    
    if final != name:
        logger.debug(f"Sanitized filename: '{name}' -> '{final}'")

    return final


def canonical_display_filename(
    asset_name: str | None,
    file_format: str | None,
    fallback_filename: str,
    *,
    purpose: str | None = None,
) -> str:
    """Return the canonical display filename for an AssetFile.

    - Uses asset_name for consistency across derived files.
    - Preserves sidecar filenames and GDB directory member filenames.
    """
    from app.services.assets.naming import derive_asset_file_filename

    return derive_asset_file_filename(
        asset_name=asset_name,
        file_format=file_format,
        fallback_filename=fallback_filename,
        purpose=purpose,
    )

def normalize_filename(filename: str) -> str:
    """Map alternate extensions to their primary counterpart (e.g. .tiff -> .tif).

    This ensures consistency across GCS paths, DB records, and frontend state.
    """
    path = Path(filename)
    ext = path.suffix.lower()

    # We use get_rule_for_extension which already checks primary + alternates
    rule = get_rule_for_extension(ext)

    if rule and ext in [alt.lower() for alt in rule.alternate_extensions]:
        new_name = path.with_suffix(rule.primary_extension).name
        # If there was a directory prefix, preserve it
        if path.parent and str(path.parent) != ".":
            return str(path.parent / new_name)
        return new_name

    return filename
