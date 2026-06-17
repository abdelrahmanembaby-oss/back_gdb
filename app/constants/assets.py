from enum import Enum
from typing import Any

# Standard feature ID used across the platform for vector joins and feature-state.
PRIMARY_FID = "griidai_fid"

# Asset scout timeout is internal processing policy, not deployment config.
METADATA_SCOUT_TIMEOUT_SECONDS = 180


class AssetKind(str, Enum):
    """Top-level asset kind used across the platform and agent."""

    VECTOR = "vector"
    RASTER = "raster"
    TABULAR = "tabular"
    OTHER = "other"


# Maps internal pipeline file_format strings to their AssetKind.
# Used by reconcile_kind() to short-circuit kind detection when the format is known.
# These are internal/optimized formats — never user-facing upload or export formats.
INTERNAL_FORMAT_KINDS: dict[str, AssetKind] = {
    "geoparquet": AssetKind.VECTOR,
    "pmtiles": AssetKind.VECTOR,
    "cog": AssetKind.RASTER,
    "geotiff": AssetKind.RASTER,
}

# Keys used in asset.metadata_ for scout validation failures.
# Both asset_service (writer) and upload_service (reader) must use these constants.
METADATA_VALIDATION_ERROR_KEY = "validation_error"
METADATA_ERROR_MESSAGE_KEY = "error_message"


ASSET_BLOCKING_ISSUE_MISSING_CRS = "missing_crs"
ASSET_BLOCKING_ISSUE_UNREADABLE_FILE = "unreadable_file"
ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION = "unsupported_flatgeobuf_version"
ASSET_BLOCKING_ISSUE_STORAGE_UNAVAILABLE = "storage_unavailable"

# Centralized whitelist for error codes that are safe to show to the user.
# Any error NOT in this list will be replaced with a generic "Processing failed" message.
# Must stay in sync with VALIDATION_ERROR_CODES in src/utils/uploadState.ts (frontend).
VALIDATION_ERROR_CODES = {
    "DATA_VALIDATION",
    ASSET_BLOCKING_ISSUE_MISSING_CRS,
    ASSET_BLOCKING_ISSUE_UNREADABLE_FILE,
    ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION,
    "FILE_SIZE_LIMIT_EXCEEDED",
    "STORAGE_QUOTA_EXCEEDED",
}


def make_blocking_issue(code: str, message: str, **extra: Any) -> dict[str, Any]:
    issue = {"code": code, "message": message}
    issue.update({k: v for k, v in extra.items() if v is not None})
    return issue
