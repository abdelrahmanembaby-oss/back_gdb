"""Centralized backend naming policy for assets, files, and tool outputs."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from app.constants.formats import get_allowed_tool_output_extensions
from app.utils.files import extract_canonical_basename
from app.utils.file_handling import (
    get_storage_extension_for_format,
    normalize_filename,
    sanitize_filename,
)


def normalize_asset_name(name: str | None, *, default: str = "Untitled Asset") -> str:
    """Return a clean user-facing asset name without altering the original characters.

    We intentionally do NOT sanitize (replace spaces/special chars with underscores)
    because Asset.name is a display-only field — all storage operations use asset_id
    and AssetFile.storage_path, never the asset name.  Preserving the original name
    means "A B" and "A_B" remain distinct, so uploads of genuinely different files
    are no longer forced into a false collision with a confusing "(2)" suffix.
    """
    return (name or "").strip() or default


def strip_known_asset_extension(name: str | None) -> str | None:
    """Strip a known output extension from a logical asset name when present."""
    if not name:
        return name

    path = Path(name.strip())
    suffix = path.suffix.lower()
    known_exts = get_allowed_tool_output_extensions()
    if suffix in known_exts:
        return path.stem
    return name


def derive_asset_display_name(name: str | None) -> str:
    """Return a user-facing asset label without a known file extension suffix."""
    base = (name or "").strip()
    if not base:
        return ""

    stripped = strip_known_asset_extension(base)
    return (stripped or base).strip()


def normalize_upload_filename(filename: str) -> str:
    """Normalize an uploaded filename before collision checks or persistence."""
    clean = sanitize_filename(Path(filename).name)
    return normalize_filename(clean)


def derive_upload_asset_name(requested_name: str | None, filenames: Iterable[str]) -> str:
    """Choose the logical asset name for a new upload session."""
    names = list(filenames)
    canonical_basename = extract_canonical_basename(names)
    preferred = canonical_basename or requested_name
    return normalize_asset_name(preferred)


def derive_manifest_asset_name(
    *,
    explicit_name: str | None,
    filename: str | None,
    path: str | None,
) -> str:
    """Choose the logical asset name when registering a tool-generated artifact."""
    if explicit_name and explicit_name.strip():
        return normalize_asset_name(strip_known_asset_extension(explicit_name))
    if filename:
        return normalize_asset_name(Path(filename).stem)
    if path:
        return normalize_asset_name(Path(path).stem)
    return "Untitled Asset"


def derive_asset_file_filename(
    *,
    asset_name: str | None,
    file_format: str | None,
    fallback_filename: str,
    purpose: str | None = None,
) -> str:
    """Return the canonical AssetFile display filename for a storage slot."""
    if purpose == "sidecar":
        return fallback_filename

    base = normalize_asset_name(asset_name or Path(fallback_filename).stem, default="")
    ext = get_storage_extension_for_format(file_format) if file_format else ""
    if not ext:
        ext = Path(fallback_filename).suffix
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    return f"{base}{ext}" if ext else base
