"""Composable validation helpers for upload-time asset scouting."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from app.constants.assets import (
    AssetKind,
    ASSET_BLOCKING_ISSUE_MISSING_CRS,
    ASSET_BLOCKING_ISSUE_UNREADABLE_FILE,
    ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION,
    METADATA_ERROR_MESSAGE_KEY,
    METADATA_VALIDATION_ERROR_KEY,
    make_blocking_issue,
)
from app.models.files import AssetStatus
from app.services.gis.vector.discovery import _check_flatgeobuf_version


@dataclass(frozen=True)
class ScoutValidationIssue:
    """Single validation outcome emitted by a scout validator."""

    code: str
    message: str
    suggested_status: AssetStatus
    metadata_patch: dict[str, Any] = field(default_factory=dict)
    blocking_issue: Optional[dict[str, Any]] = None
    retryable_error: Optional[str] = None


@dataclass(frozen=True)
class ScoutValidationResult:
    """Merged output from one or more scout validation issues."""

    metadata: dict[str, Any]
    suggested_status: AssetStatus
    blocking_issues: list[dict[str, Any]] = field(default_factory=list)
    primary_issue: Optional[ScoutValidationIssue] = None


_STATUS_PRIORITY: dict[AssetStatus, int] = {
    AssetStatus.READY: 0,
    AssetStatus.PROCESSING: 1,
    AssetStatus.ACTION_REQUIRED: 2,
    AssetStatus.FAILED: 3,
}


def _pick_primary_issue(issues: Iterable[ScoutValidationIssue]) -> Optional[ScoutValidationIssue]:
    issue_list = list(issues)
    if not issue_list:
        return None
    return max(
        issue_list,
        key=lambda issue: (_STATUS_PRIORITY.get(issue.suggested_status, -1), -len(issue.message)),
    )


def build_validation_result(
    *,
    metadata: dict[str, Any],
    default_status: AssetStatus,
    issues: Iterable[ScoutValidationIssue],
) -> ScoutValidationResult:
    """Merge validation issues into a single scout-facing decision."""
    issue_list = list(issues)
    merged_metadata = dict(metadata or {})
    blocking_issues: list[dict[str, Any]] = []

    for issue in issue_list:
        merged_metadata.update(issue.metadata_patch or {})
        if issue.blocking_issue is not None:
            blocking_issues.append(issue.blocking_issue)

    primary_issue = _pick_primary_issue(issue_list)
    suggested_status = primary_issue.suggested_status if primary_issue else default_status

    if primary_issue:
        merged_metadata[METADATA_VALIDATION_ERROR_KEY] = primary_issue.code
        merged_metadata[METADATA_ERROR_MESSAGE_KEY] = primary_issue.message

    return ScoutValidationResult(
        metadata=merged_metadata,
        suggested_status=suggested_status,
        blocking_issues=blocking_issues,
        primary_issue=primary_issue,
    )


def validate_flatgeobuf_version(path: Path | str) -> list[ScoutValidationIssue]:
    """Reject unsupported FlatGeobuf versions before heavier metadata extraction."""
    suffix = Path(str(path).rstrip("/")).suffix.lower()
    if suffix not in (".fgb", ".flatgeobuf"):
        return []

    fgb_version = _check_flatgeobuf_version(path)
    if fgb_version is None or fgb_version == 3:
        return []

    message = (
        f"This file uses FlatGeobuf version {fgb_version} which is not supported "
        "(only version 3 is). Please re-export as FlatGeobuf v3, GeoPackage (.gpkg), or GeoJSON."
    )
    return [
        ScoutValidationIssue(
            code=ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION,
            message=message,
            suggested_status=AssetStatus.FAILED,
            metadata_patch={
                METADATA_VALIDATION_ERROR_KEY: ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION,
                METADATA_ERROR_MESSAGE_KEY: message,
            },
            blocking_issue=make_blocking_issue(
                ASSET_BLOCKING_ISSUE_UNSUPPORTED_FLATGEOBUF_VERSION,
                message,
            ),
        )
    ]


def validate_missing_raster_crs(*, raster_crs: Optional[str], has_prj_sidecar: bool) -> list[ScoutValidationIssue]:
    if raster_crs or has_prj_sidecar:
        return []

    message = "This file has no coordinate reference system (CRS). Assign a CRS to continue processing."
    return [
        ScoutValidationIssue(
            code=ASSET_BLOCKING_ISSUE_MISSING_CRS,
            message=message,
            suggested_status=AssetStatus.ACTION_REQUIRED,
            blocking_issue=make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, message),
        )
    ]


def validate_invalid_raster_prj(*, prj_error: Optional[str]) -> list[ScoutValidationIssue]:
    if not prj_error:
        return []

    message = "This file includes an invalid .prj sidecar. Assign a CRS to continue processing."
    return [
        ScoutValidationIssue(
            code=ASSET_BLOCKING_ISSUE_MISSING_CRS,
            message=message,
            suggested_status=AssetStatus.ACTION_REQUIRED,
            blocking_issue=make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, message),
        )
    ]



def validate_missing_vector_crs(*, vector_crs: Optional[str]) -> list[ScoutValidationIssue]:
    if vector_crs:
        return []

    message = "This file has no coordinate reference system (CRS). Assign a CRS to continue processing."
    return [
        ScoutValidationIssue(
            code=ASSET_BLOCKING_ISSUE_MISSING_CRS,
            message=message,
            suggested_status=AssetStatus.ACTION_REQUIRED,
            blocking_issue=make_blocking_issue(ASSET_BLOCKING_ISSUE_MISSING_CRS, message),
        )
    ]


def validate_vector_readability(
    *,
    metadata: dict[str, Any],
    cloud_uri: Optional[str],
) -> list[ScoutValidationIssue]:
    if not metadata.get("error") and metadata.get("layers"):
        return []

    read_error = metadata.get("error") or "No readable layers found in file."
    is_permanent = bool(metadata.get("permanent_error"))

    if cloud_uri and not is_permanent:
        return [
            ScoutValidationIssue(
                code=ASSET_BLOCKING_ISSUE_UNREADABLE_FILE,
                message=read_error,
                suggested_status=AssetStatus.FAILED,
                retryable_error=f"Vector file not readable: {read_error}",
            )
        ]

    message = f"This file could not be read: {read_error}"
    return [
        ScoutValidationIssue(
            code=ASSET_BLOCKING_ISSUE_UNREADABLE_FILE,
            message=message,
            suggested_status=AssetStatus.FAILED,
            metadata_patch={
                METADATA_VALIDATION_ERROR_KEY: ASSET_BLOCKING_ISSUE_UNREADABLE_FILE,
                METADATA_ERROR_MESSAGE_KEY: read_error,
            },
            blocking_issue=make_blocking_issue(ASSET_BLOCKING_ISSUE_UNREADABLE_FILE, message),
        )
    ]


def apply_catalog_handoff(
    metadata: dict[str, Any],
    issues: Iterable[ScoutValidationIssue],
    *,
    kind: AssetKind,
) -> dict[str, Any]:
    """Apply cross-cutting metadata adjustments required by specific issues."""
    from app.utils.asset_workflow import mark_catalog_handoff_metadata

    issue_codes = {issue.code for issue in issues}
    if kind in (AssetKind.RASTER, AssetKind.VECTOR) and ASSET_BLOCKING_ISSUE_MISSING_CRS in issue_codes:
        return mark_catalog_handoff_metadata(metadata)
    return metadata
