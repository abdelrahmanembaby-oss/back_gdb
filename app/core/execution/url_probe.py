"""URL probing utilities for pre-dispatch tier sizing.

Used by the TaskDispatcher to estimate file size and format before a
download_file job is scheduled, so the correct compute tier can be selected
without waiting for the actual download to start.
"""

from typing import Any, Dict, Optional

from app.core.logging import logger

# ---------------------------------------------------------------------------
# Format detection tables
# ---------------------------------------------------------------------------

def _build_format_maps() -> tuple[Dict[str, str], Dict[str, str]]:
    """Build content-type and extension maps from FORMAT_REGISTRY.

    Only ingestible formats are included. Non-ingestible formats (gpkg, gml,
    gpx) are intentionally excluded — the download_file tool rejects them
    before any download attempt.

    Extra mappings for archives and raster variants not covered by mime_type
    entries in FORMAT_REGISTRY are added as explicit overrides.
    """
    from app.constants.formats import FORMAT_REGISTRY

    content_type_map: Dict[str, str] = {}
    extension_map: Dict[str, str] = {}

    for fmt in FORMAT_REGISTRY.values():
        if not fmt.can_ingest:
            continue
        if fmt.mime_type:
            content_type_map[fmt.mime_type] = fmt.format_id
        extension_map[fmt.primary_extension] = fmt.format_id
        for alt in fmt.alternate_extensions:
            extension_map[alt] = fmt.format_id

    # Extra content-type overrides for formats not covered by mime_type in FORMAT_REGISTRY.
    content_type_map.update({
        "application/zip": "shapefile",    # most zipped GIS payloads are shapefiles
        "application/x-netcdf": "cog",     # treat NetCDF/HDF as raster
        "application/x-hdf": "cog",
    })
    extension_map.update({
        ".zip": "shapefile",
        ".nc": "cog", ".hdf": "cog", ".hdf5": "cog",
    })

    return content_type_map, extension_map


CONTENT_TYPE_TO_FORMAT, EXTENSION_TO_FORMAT = _build_format_maps()

# Conservative fallback size when Content-Length is absent (512 MB).
# T-shirt bucket: 0.5 GB × 3.2 (raster/unknown expansion) + 2.0 GB base = 3.6 GB → 8 GB tier.
UNKNOWN_DOWNLOAD_SIZE_BYTES: int = 512 * 1024 * 1024
UNKNOWN_ARCHIVE_DOWNLOAD_SIZE_BYTES: int = 1024 * 1024 * 1024
ARCHIVE_SIZE_MULTIPLIER: int = 3
ARCHIVE_CONTENT_TYPES = {
    "application/zip",
    "application/x-zip-compressed",
}
ARCHIVE_EXTENSIONS = {".zip"}


# ---------------------------------------------------------------------------
# Probe result
# ---------------------------------------------------------------------------

class UrlProbeResult:
    """Result of a HEAD probe against a remote URL."""

    __slots__ = ("size_bytes", "file_format", "probed", "is_archive")

    def __init__(
        self,
        size_bytes: Optional[int],
        file_format: Optional[str],
        probed: bool,
        is_archive: bool,
    ) -> None:
        self.size_bytes = size_bytes
        self.file_format = file_format
        self.probed = probed
        self.is_archive = is_archive

    @property
    def effective_size_bytes(self) -> int:
        """Return probed size or the conservative fallback."""
        base_size = self.size_bytes if self.size_bytes is not None else (
            UNKNOWN_ARCHIVE_DOWNLOAD_SIZE_BYTES if self.is_archive else UNKNOWN_DOWNLOAD_SIZE_BYTES
        )
        if self.is_archive:
            return base_size * ARCHIVE_SIZE_MULTIPLIER
        return base_size

    @property
    def size_source(self) -> str:
        if self.size_bytes is not None:
            return "HEAD"
        return "probed-no-length" if self.probed else "fallback"


# ---------------------------------------------------------------------------
# Probe logic
# ---------------------------------------------------------------------------

async def probe_url(url: str) -> UrlProbeResult:
    """Issue a HEAD request to infer file size and format from a remote URL.

    Resolution order for file_format:
        1. Content-Type header  (stripped of charset/boundary suffixes)
        2. URL path extension   (fallback for servers that return generic types)

    Returns a UrlProbeResult.  On any network error, returns an un-probed
    result so the caller falls back to UNKNOWN_DOWNLOAD_SIZE_BYTES.
    """
    import httpx
    from pathlib import PurePosixPath
    from urllib.parse import urlparse

    size_bytes: Optional[int] = None
    file_format: Optional[str] = None
    probed = False
    is_archive = False

    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(8.0, connect=5.0),
        ) as client:
            resp = await client.head(url, headers={"User-Agent": "griidai-sizer"})
            resp.raise_for_status()
            probed = True

            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit():
                size_bytes = int(content_length)

            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            file_format = CONTENT_TYPE_TO_FORMAT.get(content_type)

            suffix = PurePosixPath(urlparse(url).path).suffix.lower()
            is_archive = content_type in ARCHIVE_CONTENT_TYPES or suffix in ARCHIVE_EXTENSIONS

            if not file_format:
                file_format = EXTENSION_TO_FORMAT.get(suffix)

    except Exception as exc:
        logger.warning(f"UrlProbe: HEAD failed for {url[:80]!r} ({type(exc).__name__}): {exc}")

    return UrlProbeResult(size_bytes=size_bytes, file_format=file_format, probed=probed, is_archive=is_archive)
