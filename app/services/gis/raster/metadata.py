"""Canonical raster metadata helpers."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, Optional
from pyproj import CRS as PyprojCRS

from app.core.logging import logger
from app.services.gis.vector.crs import normalize_crs
from app.services.gis.raster.schema import (
    build_raster_asset_metadata,
    build_raster_file_metadata,
)

_AUTH_ERROR_FRAGMENTS = (
    "GS_SECRET_ACCESS_KEY",
    "GS_ACCESS_KEY_ID",
    "GS_OAUTH2_REFRESH_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "credentials",
    "authentication",
    "unauthorized",
    "403",
)

_TRANSIENT_CLOUD_OBJECT_ERROR_FRAGMENTS = (
    "does not exist in the file system",
    "does not exist",
    "not recognized as a supported dataset name",
    "no such file",
)
_CLOUD_METADATA_RETRY_DELAYS_SECONDS = (0.25, 0.5, 1.0, 2.0)
def configure_gdal_gcs_auth() -> None:
    """Configure GDAL auth so /vsigs/ can read GCS objects."""
    from app.services.storage.gcs_auth import configure_gcs_auth
    configure_gcs_auth()


def _is_transient_missing_cloud_object_error(detail: Any) -> bool:
    message = str(detail or "").lower()
    if "/vsigs/" not in message:
        return False
    return any(fragment in message for fragment in _TRANSIENT_CLOUD_OBJECT_ERROR_FRAGMENTS)


def _clear_vsigs_cache(file_path: str) -> None:
    """Best-effort clear of GDAL /vsicurl/ caches for a specific object."""
    from osgeo import gdal

    try:
        partial_clear = getattr(gdal, "VSICurlPartialClearCache", None)
        if callable(partial_clear):
            partial_clear(file_path)
            return
    except Exception as exc:
        logger.debug(f"[extract_raster_metadata] Partial VSICurl cache clear failed: {exc}")

    try:
        clear_all = getattr(gdal, "VSICurlClearCache", None)
        if callable(clear_all):
            clear_all()
    except Exception as exc:
        logger.debug(f"[extract_raster_metadata] Full VSICurl cache clear failed: {exc}")


def _read_gdal_info_with_cloud_retries(
    file_path: str,
    *,
    stats_flag: bool,
    approx_flag: bool,
) -> dict:
    """Read GDAL info, retrying transient /vsigs/ object-missing errors."""
    from osgeo import gdal

    last_exc: Exception | None = None
    attempts = len(_CLOUD_METADATA_RETRY_DELAYS_SECONDS) + 1

    for attempt in range(1, attempts + 1):
        try:
            # Avoid stale cached directory/object metadata for the just-written blob.
            gdal.SetConfigOption("CPL_VSIL_CURL_NON_CACHED", file_path)
            info = gdal.Info(
                file_path,
                format="json",
                stats=stats_flag,
                approxStats=approx_flag,
            )
            if not info:
                raise RuntimeError("gdal.Info returned nothing")
            return info
        except Exception as exc:
            if not _is_transient_missing_cloud_object_error(exc):
                raise

            last_exc = exc
            if attempt >= attempts:
                break

            delay = _CLOUD_METADATA_RETRY_DELAYS_SECONDS[attempt - 1]
            logger.warning(
                "[extract_raster_metadata] transient /vsigs/ miss for %s on attempt %d/%d; "
                "clearing GDAL cache and retrying in %.2fs",
                file_path,
                attempt,
                attempts,
                delay,
            )
            _clear_vsigs_cache(file_path)
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc
        # let the caller wrap/log the final error consistently


def check_cog(file_path: Path | str) -> tuple[bool, list[str]]:
    """Check whether a raster is a valid COG for local or cloud paths."""
    from app.services.gis.raster.conversion import is_cog

    file_str = str(file_path)
    if file_str.startswith(("gs://", "gcss://")):
        vsigs_path = file_str.replace("gcss://", "gs://").replace("gs://", "/vsigs/")
        configure_gdal_gcs_auth()
        try:
            valid, errors, _ = is_cog(vsigs_path)
        except Exception as exc:
            logger.debug(f"[check_cog] Exception during cloud COG check: {exc}")
            return False, ["cloud COG check unavailable"]

        if not valid and errors:
            lowered = " ".join(errors).lower()
            if any(frag.lower() in lowered for frag in _AUTH_ERROR_FRAGMENTS):
                logger.debug(f"[check_cog] GCS auth error during COG check: {errors}")
                return False, ["cloud COG check unavailable (no GCS credentials)"]
    else:
        valid, errors, _ = is_cog(file_path)

    return valid, errors


def normalize_raster_source_path(file_path: Path | str) -> Path | str:
    """Normalize cloud raster paths to GDAL-readable /vsigs/ paths."""
    file_str = str(file_path)
    if file_str.startswith(("gs://", "gcss://")):
        return file_str.replace("gcss://", "gs://").replace("gs://", "/vsigs/")
    return file_path


def resolve_raster_prj_crs(file_path: Path) -> Optional[str]:
    """Resolve a same-stem .prj sidecar CRS for a raster source file."""
    prj_path = file_path.with_suffix(".prj")
    if not prj_path.exists():
        return None

    try:
        wkt_text = prj_path.read_text(encoding="utf-8").strip()
    except Exception:
        logger.exception("Failed reading raster .prj sidecar: %s", prj_path)
        raise

    if not wkt_text:
        logger.warning("Raster .prj sidecar is empty: %s", prj_path)
        raise ValueError(f"Empty raster .prj sidecar: {prj_path}")

    try:
        parsed = PyprojCRS.from_wkt(wkt_text)
    except Exception:
        logger.exception("Invalid raster .prj sidecar: %s", prj_path)
        raise ValueError(f"Invalid raster .prj sidecar: {prj_path}")

    normalized = normalize_crs(parsed.to_wkt())
    if normalized:
        return normalized

    authority = parsed.to_authority()
    if authority:
        return f"{authority[0]}:{authority[1]}"

    logger.warning("Raster .prj sidecar could not be normalized: %s", prj_path)
    raise ValueError(f"Unrecognized raster .prj CRS: {prj_path}")


def finalize_raster_source_state(
    *,
    metadata: dict[str, Any],
    normalized_path: Path | str,
    source_crs_override: Optional[str] = None,
    fallback_resolved_crs: Optional[str] = None,
    fallback_crs_error: Optional[str] = None,
    check_cog_validity: bool = False,
) -> Dict[str, Any]:
    """Finalize raster readiness state from extracted metadata and CRS fallbacks."""
    resolved_override = normalize_crs(source_crs_override) or source_crs_override
    resolved_crs = resolved_override

    if metadata.get("error"):
        return {
            "metadata": metadata,
            "resolved_crs": resolved_crs,
            "prj_error": fallback_crs_error,
            "is_cog": False,
            "cog_errors": [],
        }

    if resolved_override:
        raster_facts = dict(metadata.get("raster_facts") or {})
        raster_facts["crs"] = resolved_override
        metadata["raster_facts"] = raster_facts

    if not resolved_crs:
        resolved_crs = (metadata.get("raster_facts") or {}).get("crs")

    if fallback_resolved_crs and not resolved_crs:
        resolved_crs = fallback_resolved_crs
        raster_facts = dict(metadata.get("raster_facts") or {})
        raster_facts["crs"] = fallback_resolved_crs
        metadata["raster_facts"] = raster_facts

    is_cog_valid = False
    cog_errors: list[str] = []
    if check_cog_validity and resolved_crs:
        is_cog_valid, cog_errors = check_cog(normalized_path)

    return {
        "metadata": metadata,
        "resolved_crs": resolved_crs,
        "prj_error": fallback_crs_error,
        "is_cog": is_cog_valid,
        "cog_errors": cog_errors,
    }


def _slim_raster_metadata(info: dict) -> dict:
    """Normalize GDAL info fields into canonical raster metadata."""
    stac_bands = info.get("stac", {}).get("eo:bands", [])
    stac_desc_map = {
        i + 1: b.get("description") or b.get("name")
        for i, b in enumerate(stac_bands)
    }

    slimmed_bands = []
    for b in info.get("bands", []):
        band_idx = b.get("band")
        stats = {}
        if b.get("minimum") is not None:
            stats["min"] = b.get("minimum")
        if b.get("maximum") is not None:
            stats["max"] = b.get("maximum")
        if b.get("mean") is not None:
            stats["mean"] = b.get("mean")
        if b.get("stdDev") is not None:
            stats["std"] = b.get("stdDev")
        band_meta = {
            "band": band_idx,
            "type": b.get("type"),
            "description": b.get("description") or stac_desc_map.get(band_idx),
            "colorInterpretation": b.get("colorInterpretation"),
            "noDataValue": b.get("noDataValue"),
            "scale": b.get("scale"),
            "offset": b.get("offset"),
            **stats,
        }
        slimmed_bands.append(band_meta)

    raw_meta = info.get("metadata", {})
    clean_meta = {}
    base_domain = raw_meta.get("", {})
    for key in ["AREA_OR_POINT", "TIFFTAG_SOFTWARE", "TIFFTAG_DATETIME"]:
        if base_domain.get(key):
            clean_meta[key] = base_domain[key]

    description = info.get("description")
    if description and (
        description.startswith("/")
        or description.startswith("\\")
        or (len(description) > 2 and description[1] == ":")
    ):
        description = Path(description).name

    raw_wkt = info.get("coordinateSystem", {}).get("wkt")
    normalized_crs = normalize_crs(raw_wkt) if raw_wkt else None

    geo_transform = info.get("geoTransform") or []

    # Calculate "Smart Summary" for dtype
    all_band_types = [b.get("type") for b in slimmed_bands if b.get("type")]
    unique_types = sorted(list(set(all_band_types)))

    if len(unique_types) == 1:
        dtype = unique_types[0]
    elif len(unique_types) > 1:
        dtype = f"Mixed ({', '.join(unique_types)})"
    else:
        dtype = None

    nodata_vals = {b.get("noDataValue") for b in slimmed_bands if b.get("noDataValue") is not None}
    if len(nodata_vals) == 1:
        nodata = nodata_vals.pop()
    elif len(nodata_vals) > 1:
        from app.core.logging import logger as _logger
        _logger.warning(f"_slim_raster_metadata: bands have differing nodata values {nodata_vals} — using band 1 nodata")
        nodata = slimmed_bands[0].get("noDataValue") if slimmed_bands else None
    else:
        nodata = None

    # Extract block size from the first band if available
    block_size = None
    if info.get("bands") and len(info["bands"]) > 0:
        block_size = info["bands"][0].get("block")

    raster_facts = {
        "crs": normalized_crs or raw_wkt,
        "width": info.get("width"),
        "height": info.get("height"),
        "geo_transform": geo_transform,
        "block_size": block_size,
        "bands_count": info.get("bands_count"),
        "dtype": dtype,
        "nodata": nodata,
    }

    # High-level visuals block for Agent.
    # Store only the class count — the full RGBA dict is dead weight in the DB:
    # paletted COGs carry the color table embedded in the file (TiTiler reads it
    # natively), and the agent has no use for raw RGBA values.
    from app.utils.raster_viz import gdal_color_table_to_dict_colormap
    visuals = {}
    if info.get("color_table"):
        trimmed = gdal_color_table_to_dict_colormap(
            info["color_table"],
            nodata_sentinel=raster_facts.get("nodata"),
        )
        if trimmed:
            visuals["colormap_class_count"] = len(trimmed)

    file_facts = {
        "driver": info.get("driverShortName"),
        "crs_native": raw_wkt,
        "description": description,
    }

    asset_meta = build_raster_asset_metadata(
        raster_facts=raster_facts,
        visuals=visuals,
    )
    if info.get("bounds") is not None:
        asset_meta["bounds_wgs84"] = info.get("bounds")
    file_meta = build_raster_file_metadata(
        file_facts=file_facts,
        bands=slimmed_bands,
    )
    return {**asset_meta, **file_meta}


def split_raster_metadata(full_meta: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Split raster metadata into asset-level and file-level components."""
    full_meta = dict(full_meta or {})
    asset_meta: Dict[str, Any] = {}
    file_meta: Dict[str, Any] = {}

    for key in ("raster_facts", "visuals", "bounds_wgs84"):
        if key in full_meta:
            asset_meta[key] = full_meta.pop(key)

    for key in ("file_facts", "bands"):
        if key in full_meta:
            file_meta[key] = full_meta.pop(key)

    return asset_meta, file_meta


def extract_metadata_from_dataset(gdal_dataset, kind: str = None) -> Dict[str, Any]:
    """Extract raster metadata from an open GDAL dataset."""
    if gdal_dataset is None:
        return {"error": "GDAL dataset is None"}

    try:
        gdal_dataset.FlushCache()
        file_path = gdal_dataset.GetDescription()
    except Exception as e:
        return {"error": f"Failed to flush/describe GDAL dataset: {e}"}

    return extract_raster_metadata(file_path)


def extract_raster_metadata(
    file_path: Path | str,
    size_bytes: Optional[int] = None,
    *,
    compute_stats: bool = False,
    approx_stats: bool = True,
) -> Dict[str, Any]:
    """Extract canonical raster metadata via gdal.Info.

    Args:
        file_path: Local path or /vsigs/ cloud path.
        size_bytes: Known file size to use when the path is a cloud URI and
                    stat() is unavailable (e.g. already known from the DB).
    """
    from osgeo import gdal

    is_cloud = str(file_path).startswith("/vsigs/")
    if is_cloud:
        configure_gdal_gcs_auth()

    stats_flag = bool(compute_stats and not approx_stats)
    approx_flag = bool(compute_stats and approx_stats)
    file_path_str = str(file_path)

    def _read_info(*, stats: bool, approx: bool):
        if is_cloud:
            return _read_gdal_info_with_cloud_retries(
                file_path_str,
                stats_flag=stats,
                approx_flag=approx,
            )
        info = gdal.Info(
            file_path_str,
            format="json",
            stats=stats,
            approxStats=approx,
        )
        if not info:
            raise RuntimeError("gdal.Info returned nothing")
        return info

    try:
        info = _read_info(stats=stats_flag, approx=approx_flag)
    except Exception as exc:
        if compute_stats and approx_stats:
            logger.warning(
                "[extract_raster_metadata] approx stats failed for %s (%s); retrying with exact stats.",
                file_path_str, exc,
            )
            try:
                info = _read_info(stats=True, approx=False)
            except Exception as exact_exc:
                logger.warning(
                    "[extract_raster_metadata] exact stats also failed for %s (%s); retrying without stats.",
                    file_path_str, exact_exc,
                )
                info = _read_info(stats=False, approx=False)
        elif compute_stats:
            # approx_stats=False path — exact stats failed, fall back to no stats
            logger.warning(
                "[extract_raster_metadata] stats failed for %s (%s); retrying without stats.",
                file_path_str, exc,
            )
            info = _read_info(stats=False, approx=False)
        else:
            raise
    finally:
        if is_cloud:
            gdal.SetConfigOption("CPL_VSIL_CURL_NON_CACHED", None)

    wgs84_bounds = None
    coords = info.get("wgs84Extent", {}).get("coordinates", [[]])[0]
    if coords:
        import math as _math
        lons = [c[0] for c in coords]
        lats = [c[1] for c in coords]
        candidate = [min(lons), min(lats), max(lons), max(lats)]
        if all(_math.isfinite(v) for v in candidate):
            wgs84_bounds = candidate
    info["bounds"] = wgs84_bounds

    try:
        if not is_cloud:
            local_path = Path(file_path)
            info["size_bytes"] = (
                sum(f.stat().st_size for f in local_path.rglob("*") if f.is_file())
                if local_path.is_dir()
                else local_path.stat().st_size
            )
        elif size_bytes:
            info["size_bytes"] = size_bytes
    except Exception:
        info["size_bytes"] = size_bytes or 0

    info["width"] = info["size"][0] if info.get("size") else 0
    info["height"] = info["size"][1] if info.get("size") else 0
    info["bands_count"] = len(info.get("bands", []))

    # Extract embedded GDAL color table for palette/classified rasters.
    palette_band = next(
        (b for b in info.get("bands", []) if b.get("colorInterpretation") == "Palette"),
        None,
    )
    if palette_band:
        band_idx = palette_band.get("band", 1)
        try:
            import rasterio
            with rasterio.open(str(file_path)) as src:
                cmap = src.colormap(band_idx)
                info["color_table"] = {k: list(v) for k, v in cmap.items()}
        except Exception as exc:
            logger.debug(f"[extract_raster_metadata] Could not extract color table: {exc}")

    return _slim_raster_metadata(info)


def inspect_raster_source_state(
    file_path: Path | str,
    *,
    size_bytes: Optional[int] = None,
    source_crs_override: Optional[str] = None,
    fallback_resolved_crs: Optional[str] = None,
    fallback_crs_error: Optional[str] = None,
    check_cog_validity: bool = False,
) -> Dict[str, Any]:
    """Return the shared raster CRS/COG/readiness view used by scout and preprocess."""
    normalized_path = normalize_raster_source_path(file_path)
    metadata = extract_raster_metadata(
        normalized_path,
        size_bytes=size_bytes,
        compute_stats=True,
        approx_stats=True,
    )
    return finalize_raster_source_state(
        metadata=metadata,
        normalized_path=normalized_path,
        source_crs_override=source_crs_override,
        fallback_resolved_crs=fallback_resolved_crs,
        fallback_crs_error=fallback_crs_error,
        check_cog_validity=check_cog_validity,
    )
